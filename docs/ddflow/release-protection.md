# Only main and version tags may publish

What the owner of the repository sets on GitHub so that a release can come from `main` or a `v*` tag and
from nothing else, and so that a published tag cannot be moved or deleted. Decided by the operator on
2026-12-29 (Q9b41aa105d). It takes about five minutes. Nothing in the code changes, and releases stay
automatic.

**Status: not applied yet.** Read from GitHub on 2026-12-30: the `release` environment has no
restriction, administrators may bypass it, and the repository has no rulesets.

## 1. Limit the `release` environment

The jobs that publish to PyPI and Docker Hub run in this environment (`.github/workflows/publish.yml`).

1. Open <https://github.com/delian/ddflow-mcp/settings/environments> and choose **release**.
2. Under **Deployment branches and tags**, change **No restriction** to **Selected branches and tags**.
3. Choose **Add deployment branch or tag rule**. Ref type **Branch**, name pattern `main`. **Add rule**.
4. Choose it again. Ref type **Tag**, name pattern `v*`. **Add rule**. Branches and tags need a rule each:
   a branch that is called `v1` does not match the tag rule.
5. Clear **Allow administrators to bypass configured protection rules**, and **Save protection rules**.
6. Leave **Required reviewers** off. With it on, every release would wait for a person, which you decided
   against on 2026-10-01.

**Check** (no login needed):

```console
$ curl -s https://api.github.com/repos/delian/ddflow-mcp/environments/release
$ curl -s https://api.github.com/repos/delian/ddflow-mcp/environments/release/deployment-branch-policies
```

The first must show `"can_admins_bypass": false` and `"custom_branch_policies": true`. The second must
list exactly two rules: `main` of type `branch` and `v*` of type `tag`. Before the change the second
answers `Not Found`.

## 2. Protect the version tags

1. Open <https://github.com/delian/ddflow-mcp/settings/rules>, then **New ruleset**, **New tag ruleset**.
2. Name it `version tags`. Set the enforcement status to **Active** (it starts as Disabled).
3. Leave the bypass list empty. You can still switch the ruleset off if a tag ever has to go.
4. Under **Target tags**, **Add a target**, include by pattern: `v*`.
5. Select **Restrict updates**, **Restrict deletions** and **Block force pushes**.
6. **Do not select Restrict creations.** The last job of the publish workflow creates the `v*` tag itself.
   With that rule the packages would be published and the tag and the GitHub release would be missing.
7. **Create**.

**Check:**

```console
$ curl -s https://api.github.com/repos/delian/ddflow-mcp/rulesets
```

It must list one ruleset with `"target": "tag"` and `"enforcement": "active"`. Take its `id` and read it:

```console
$ curl -s https://api.github.com/repos/delian/ddflow-mcp/rulesets/ID
```

`conditions.ref_name.include` must be `refs/tags/v*`, and `rules` must hold the types `update`,
`deletion` and `non_fast_forward`, and not `creation`.

Do not test with a `v*` tag of your own: pushing one starts a real release.

## 3. Two things to look at while you are there

The limit of step 1 holds only for what is tied to the environment, and neither of these can be read from
outside:

- **Docker Hub.** On the page of the **release** environment, `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`
  must be listed under **Environment secrets**. If they are at
  <https://github.com/delian/ddflow-mcp/settings/secrets/actions> under **Repository secrets** instead, a
  workflow on any branch can read them. Then add them to the environment first, with a new token, and
  delete the repository ones.
- **PyPI.** At <https://pypi.org/manage/project/ddflow-mcp/settings/publishing/> the trusted publisher
  must name the environment `release`. If it names none, PyPI does not ask for the environment and step 1
  does not limit it. Then add a publisher with the same owner, repository and workflow `publish.yml` and
  the environment `release`, check that it is listed, and only then remove the old one.

## 4. The next release

The next push to `main` that changes shipped code releases as before. In its **publish** run, `pypi` and
`docker` must start, and `tag` must create the new `v*` tag. A job that is refused says that the branch or
tag is not allowed to deploy to `release`: then a rule of step 1 is missing or misspelt.

## What this does not cover

- **The MCP registry.** Its job proves itself with the repository's own identity and does not use the
  `release` environment, so step 1 does not limit it (SO-release-registry-env).
- **Creating a `v*` tag.** Whoever may push to the repository can still create a new one, and that starts
  a release. On a repository with one owner that is you, and programs you gave write access.
- **`main` itself.** Anything that may push to `main` can release. These settings do not protect it.

## Record

| What | Set on | Checked by |
|---|---|---|
| `release` limited to `main` and `v*` | not yet | |
| administrators cannot bypass | not yet | |
| `v*` tags cannot be moved or deleted | not yet | |
| Docker Hub secrets are in the environment | not yet | |
| PyPI publisher names `release` | not yet | |
