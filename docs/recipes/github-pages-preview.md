# Recipe: GitHub Pages preview provider (#73)

`endpoint.preview.provider: github-pages` publishes each preview as a
sub-path of the repository's own GitHub Pages site. It is the preview
provider that ran live in the 2026-10-06 dogfood run: eight previews were
published, smoke-tested and removed
([support matrix → Exercised live](support-matrix.md#exercised-live--dogfood-run-2026-10-06)).
Code: `factory_kit/preview/pages.py` (`GitHubPagesPreview`); tests:
`tests/preview/test_pages_port.py`.

## 1 — Repository prerequisites (the gh-pages layout)

- A `gh-pages` branch exists on `origin`, and Pages serves it from
  `/`: `gh api repos/<owner>/<name>/pages` reports
  `source.branch: gh-pages`, `source.path: /` and an `html_url`.
  Anything else is the readiness blocker `pages-not-configured`, and the
  driver refuses to start with the same name.
- The site root belongs to you; the factory writes only under
  `previews/<preview_id>/`. In the dogfood repository, production
  deploys to the root were separate operator commits
  (`production_deploy` stays disabled for the kit).
- The `gh` credential on the operator host can push to `gh-pages`. The
  push goes to `https://github.com/<owner>/<name>.git` through the `gh`
  credential helper; no token is passed in argv or the environment.
- With a declared `publication` identity (#156) the push runs under that
  identity instead, and the operator's credential is never used for it.
  The publication login or GitHub App needs push access to `gh-pages`
  (Contents: write for an App). Its token reaches only an isolated
  `git push`, as `GH_TOKEN` through gh's credential helper, and the login
  is re-read before every push. A token for another login, a missing
  token or an expired App installation token (they last 60 minutes;
  restart `factory-run` with a fresh one) makes the preview wait with
  `actor-unresolved`. The preview's reads (`git fetch`, the Pages,
  builds, contents and commits API calls) still use the operator's `gh`,
  and the `gh-pages` commits keep the operator's git author.
- `curl` is on the driver's `PATH` (serve check and smoke), along with
  the tools your build commands need (for example `node`/`npm`).

The layout on `gh-pages`:

```text
/                           ← your site (operator-owned)
.nojekyll                   ← added once if missing, so _astro/-style dirs are served
previews/
  <preview_id>/             ← one directory per preview (factory-owned)
    index.html …            ← the build output
    factory-preview.json    ← identity: preview_id, work_key, generation,
                              head_sha, tree_sha, created_at
```

## 2 — Manifest

```yaml
endpoint:
  preview:
    provider: github-pages
    environment: preview
    visibility: public          # Pages sites are public; record it honestly
    ttl_hours: 24
    cleanup_minutes: 60
    build:
      commands: ["npm ci", "npm run build"]
      output_dir: dist
      base_env: SITE_BASE
    smoke:
      command: "curl -fsS -o /dev/null -w '%{http_code}' {url}"
      expect: "200"
      marker: "factory-kit-smoke"
```

Schema rules (`factory_kit/config/schema.py`):

- `build` is **required** for `github-pages`: `commands` is a non-empty
  list of non-empty command strings, `output_dir` is a relative path
  without `..` segments, `base_env` matches `[A-Z][A-Z0-9_]*`.
- `smoke.command` must contain `{url}`; `marker`, when set, must appear in
  the served page.
- `visibility` is one of `unlisted`, `protected`, `public`.

## 3 — The base-path build contract

A preview is served from `<html_url>previews/<preview_id>/`, not from the
site root, so every asset URL the build emits must resolve under that
sub-path. The controller tells the build where it lives through one
environment variable:

- `<base_env>` is set to the URL **path**, with leading and trailing
  slashes: `urlparse(html_url).path + "previews/<preview_id>/"`. For a
  project site at `https://<owner>.github.io/<name>/`, that is
  `/<name>/previews/<preview_id>/`; on a custom domain, the path the
  domain serves the site from.
- Your build must read it and use it as the base path. Astro, for
  example: `base: process.env.SITE_BASE ?? "/<name>/"` in
  `astro.config.mjs`, with every internal link built from
  `import.meta.env.BASE_URL`. The dogfood site made this change in
  [factory-kit-website#1](https://github.com/luongnv89/factory-kit-website/pull/1).
- The build must write `<output_dir>/index.html`. Without it the deploy
  fails with `build produced no <output_dir>/index.html`.

How the build runs:

- From an immutable `git archive` export of the exact verified head,
  never the working tree.
- Commands are split with `shlex` and run without a shell, one after
  another, each with a 900 s timeout. A failing command fails the deploy
  and names the command.
- The environment is minimal: `PATH`, `HOME`, `TMPDIR`/`LANG` when set,
  and `<base_env>`. Nothing else from the operator's environment reaches
  the build.

## 4 — Deploy, serve and smoke

For each verified head, the preview service:

1. checks that Pages serves `gh-pages` at `/`;
2. builds the export as above;
3. syncs a kit-owned `gh-pages` worktree under
   `<state-dir>/pages/<repo name>/` (fetch, hard reset, clean), replaces
   `previews/<preview_id>/` with the build output plus
   `factory-preview.json`, commits `preview <preview_id> for <head[:12]>`
   and pushes. If another writer won the race (non-fast-forward), it
   re-syncs and publishes once more; a second rejection fails cleanly,
   never with a force-push;
4. waits up to 600 s for a Pages build that covers its commit
   (`errored` fails, a timeout is ambiguous);
5. waits up to 180 s for `previews/<preview_id>/factory-preview.json` to
   serve with the matching `preview_id`;
6. runs the manifest's smoke contract against the preview URL.

The kit refuses a worktree path inside the repository's working tree,
and one that exists but is not a git worktree, rather than reset operator
files.

## 5 — Cleanup

- **When the work ends or loses its generation**, the preview service
  removes the preview: after the merge (the driver), on a cancel, and
  when the generation is fenced (the sweep). It runs `git rm -r previews/<preview_id>`,
  commit `remove preview <preview_id>`, push (one retry on a
  non-fast-forward), and must confirm the removal within
  `cleanup_minutes`.
- **TTL:** a preview never outlives `ttl_hours`; the sweep at the start
  of every driver pass retires expired ones.
- **Ownership:** only a directory whose `factory-preview.json` names the
  same `preview_id` is factory-owned. A directory without that file, or
  with another id, is never removed.
- **Provider outage:** a removal that cannot be confirmed lands
  `cleanup-pending` with a `preview-cleanup-backlog` alert, never a
  claimed removal; the next pass retries it.
- **Manual cleanup**, if you ever need it, is the same operation by hand
  on a `gh-pages` checkout: remove `previews/<preview_id>/` only after
  checking its `factory-preview.json`.

In the dogfood run, each preview was removed within seconds of its merge,
for example `prev-ef4331b3f028` for PR #10: merged 09:31:44 UTC, removal
commit at 09:31:50 UTC.

## Trust

The build runs your repository's commands on the operator host. That is
the kit's existing local trust model: workers already run the
repository's scripts on this host during acceptance, and a preview build
only starts after verified evidence for the exact head. The minimal
environment limits what the build can read from the operator's
environment; it is not a sandbox. Pages sites are public, so a preview is
public as soon as it serves. Do not use this provider for code whose
previews must stay private. See also the operator-CLI caveat in
[live-driver.md](live-driver.md#trust-caveat-the-operator-cli-trusts-the-local-host).
