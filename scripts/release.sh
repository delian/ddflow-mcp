#!/usr/bin/env sh
# Build and verify a release locally. DRY BY DEFAULT — it publishes nothing unless you
# pass `--publish`, and even then it refuses anything it has not first proved works.
#
#   scripts/release.sh                 # build wheel + image, verify both, push nothing
#   scripts/release.sh --publish       # ...then push to PyPI, Docker Hub, ghcr.io, MCP
#
# WHY THIS EXISTS ALONGSIDE .github/workflows/publish.yml. The workflow is the thing that
# actually releases -- on every push to main that changes shipped code (bumping by the impact
# the upgrade manifest declares: a patch, or a minor for a breaking change while 0.x), or on a
# `v*` tag. But a release is not reversible: PyPI refuses to re-upload
# a version, `:latest` is already on someone's disk by the time you notice, and a manifest
# in the MCP registry is what an IDE marketplace offers people. So the same checks have to
# be runnable BEFORE the tag exists, from a laptop, with no credentials — which is what
# this is. If it fails here, the tag was going to fail too, an hour later, in public.
#
# It deliberately duplicates the workflow's verification rather than sharing it. A shell
# script and a GitHub Actions YAML cannot share logic without a third file that neither
# obviously runs; two readable copies of six checks beat one clever indirection, and the
# version-agreement check below is the one that catches the drift between them.
set -eu

PUBLISH=0
for arg in "$@"; do
  case "$arg" in
    --publish) PUBLISH=1 ;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown argument: $arg (try --help)" >&2; exit 2 ;;
  esac
done

cd "$(git rev-parse --show-toplevel)"
say() { printf '\n== %s\n' "$1"; }
die() { printf '\nFAILED: %s\n' "$1" >&2; exit 1; }

IMAGE_DH="docker.io/delian/ddflow-mcp"
IMAGE_GH="ghcr.io/delian/ddflow-mcp"

# ---------------------------------------------------------------- 1. versions agree
say "versions"
VERSION=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' ddflow/__init__.py | head -n 1)
SRV=$(python3 -c 'import json;print(json.load(open("server.json"))["version"])')
[ -n "$VERSION" ] || die "no __version__ in ddflow/__init__.py"
[ "$VERSION" = "$SRV" ] || die "ddflow/__init__.py $VERSION != server.json $SRV (run scripts/render_server_json.py)"
python3 scripts/render_server_json.py --check || die "server.json is not the render of server.template.json"
# Every OCI identifier's TAG must be the version. One left at an old tag publishes a
# manifest that points at the previous image: discoverable, installable, wrong build.
python3 - "$VERSION" <<'PY' || exit 1
import json, sys
want = sys.argv[1]
pkgs = json.load(open("server.json"))["packages"]
bad = [p["identifier"] for p in pkgs
       if p.get("registryType") == "oci" and not p["identifier"].endswith(f":{want}")]
if bad:
    sys.exit(f"OCI identifiers not tagged {want}: {bad}")
# The registry rejects an OCI package carrying `version` (publish #40): the tag says it.
bad = [p["identifier"] for p in pkgs if p.get("registryType") == "oci" and "version" in p]
if bad:
    sys.exit(f"OCI packages must not have a version field: {bad}")
PY
echo "  $VERSION — ddflow/__init__.py, server.json and every OCI tag agree"

# ---------------------------------------------------------------- 1b. the upgrade manifest
say "upgrade manifest"
# A knob or event kind changed with no manifest entry reaches a project's operator
# unannounced. [release].manifest_lint decides: block (default) fails here, with the
# options (D-upgrade-manifest-lint); warn prints; off is silent.
uv run ddflow version lint || die "the release changes knobs or event kinds the upgrade manifest does not announce (see above)"

# ---------------------------------------------------------------- 1c. the declared impact
say "declared impact"
# The release is numbered by the impact its changes DECLARE (docs/ddflow/compatibility.md):
# a change the manifest marks `impact = "breaking"` is a minor release while ddflow is 0.x.
# CI chooses the bump from the same declarations (scripts/release_impact.py); a version that
# is a smaller step than they ask for is refused here, before anything is built.
uv run --frozen python scripts/release_impact.py check \
  || die "the declared version is a smaller step than the declared impact (see above)"

# ---------------------------------------------------------------- 1d. the surface
say "surface against the previous release"
# What a release exposes (CLI commands and flags, MCP tools and arguments, config knobs, event
# kinds) is compared with the previous release's committed snapshot (tests/compat/surfaces/).
# A removal or a change that breaks a caller is refused unless it is declared; the full suite
# below runs this too, but a failure here comes with the operator's options and costs seconds.
uv run --frozen pytest tests/compat/test_surface.py -q --timeout=300 || {
  cat >&2 <<'EOF'

The surface differs from the previous release in a way nothing declares. Options
(docs/ddflow/compatibility.md, decision D-compat):
  1. Keep the old name working: a renamed or removed command, flag, tool, argument or knob
     keeps answering through a declared alias until 1.0. This is the usual answer.
  2. Announce a knob or event-kind change in the upgrade manifest: `uv run ddflow version lint`
     names the entry that is missing (scripts/upgrade_manifest.py writes it).
  3. If the break is deliberate: declare `impact = "breaking"` in the manifest entry (the
     release is then a minor while ddflow is 0.x: `scripts/bump.sh minor`) and, for a command,
     flag, tool or argument, list it in DECLARED in tests/compat/test_surface.py with the bug
     that tracks it.
EOF
  die "the surface changed without a declaration (see above)"
}

# ---------------------------------------------------------------- 2. the suite
say "tests"
# Under ddflow's suite slot, with ddflow's worker count: one worker per core overloaded a shared
# host and failed tests that pass on a calm one. What fails is run once more alone; a test that
# fails again stops here.
uv run --frozen python scripts/release_tests.py \
  || die "the suite is red (lists and full output above); a release is not the time to find out"
say "compatibility matrix"
# every released ddflow against this one's data, and this one's surface against theirs
uv run pytest tests/compat -m slow -q --timeout=1800 \
  || die "the compatibility matrix is red (see tests/compat)"

say "upgrade dry run from the previous release"
# The project's own upgrade, rehearsed on a throwaway clone at the previous release (decision
# D-dry-run-from-running-version): read, plan, apply with a snapshot, restore, the old ddflow on
# the upgraded copy, the MCP connect flow, two agents, merged shards. A release whose upgrade
# does not go smooth is refused here. Exit 2 (could not run: no uv, no network) refuses too:
# DDFLOW_SKIP_DRYRUN=<reason> is the recorded way past it.
if [ -n "${DDFLOW_SKIP_DRYRUN:-}" ]; then
  echo "  skipped: $DDFLOW_SKIP_DRYRUN"
else
  uv run --frozen python scripts/ci/upgrade-dry-run --previous-release --build-old --confirmations-ok \
    || die "the upgrade dry run from the previous release is red (see above)"
fi

# ---------------------------------------------------------------- 3. the wheel
say "wheel"
rm -rf dist
uv build >/dev/null || die "uv build failed"
ls dist/*.whl >/dev/null 2>&1 || die "no wheel produced"
# INSTALL it and run it. `uv build` succeeding proves the metadata parses, not that the
# console script resolves or that the package data (templates, prompts) actually shipped
# — and a wheel missing its templates fails at the first `ddflow help`, on the user's
# machine, not here.
say "wheel actually works"
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
uv venv --quiet "$TMP/venv"
VENV_PY="$TMP/venv/bin/python"
uv pip install --quiet --python "$VENV_PY" dist/*.whl || die "the wheel will not install"
"$VENV_PY" -m ddflow --version >/dev/null || die "the installed package will not run"
"$VENV_PY" -c 'from ddflow.infra.paths import templates_dir
import sys
d = templates_dir()
missing = [n for n in ("companions.toml", "prompts") if not (d / n).exists()]
sys.exit(f"package data missing from the wheel: {missing}" if missing else 0)' \
  || die "the wheel is missing its shipped templates"
echo "  installs, runs, and carries its templates"

# ---------------------------------------------------------------- 4. the image
say "image"
command -v docker >/dev/null || die "docker not on PATH"
docker build --quiet -t "$IMAGE_GH:$VERSION" . >/dev/null || die "docker build failed"
SIZE=$(docker image inspect "$IMAGE_GH:$VERSION" --format '{{.Size}}')
echo "  built $IMAGE_GH:$VERSION ($((SIZE / 1024 / 1024)) MB)"

# A built image that cannot answer `initialize` is a broken release every marketplace
# will happily offer. This is the one check that separates "it compiled" from "it works".
say "image speaks MCP"
# Against a THROWAWAY repo, not "$PWD". Mounting the source checkout looks tidier and
# is wrong twice: this repository may itself be a linked git worktree, whose `.git` is a
# FILE pointing at a gitdir outside the mount -- the container then reports "fatal: not
# a git repository" and the release dies for a reason that has nothing to do with the
# image. It also means the smoke test runs against a repo that is already adopted,
# which is not the state a new user is in.
SMOKE=$(mktemp -d)
git init -q "$SMOKE"
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}' \
  | docker run -i --rm -v "$SMOKE:/repo" "$IMAGE_GH:$VERSION" 2>/dev/null \
  | grep -q '"serverInfo"' || { rm -rf "$SMOKE"; die "the image does not answer initialize"; }
rm -rf "$SMOKE"
echo "  answers initialize over stdio"

if [ "$PUBLISH" -eq 0 ]; then
  cat <<EOF

Everything verified, nothing published.

  version   $VERSION
  wheel     $(ls dist/*.whl)
  image     $IMAGE_GH:$VERSION

To release, prefer the TAG — it runs these same checks in CI with OIDC credentials
and no stored tokens:

  git tag v$VERSION && git push origin v$VERSION

\`--publish\` from here is the escape hatch for when CI is unavailable. It needs you
already logged in to PyPI, Docker Hub and ghcr.io, and it pushes \`:latest\`, which
cannot be taken back.
EOF
  exit 0
fi

# ---------------------------------------------------------------- 5. publish
printf '\nThis PUBLISHES %s to PyPI, Docker Hub, ghcr.io and the MCP registry.\n' "$VERSION"
printf 'PyPI will not let you re-upload it and :latest moves for everyone. Type the version to confirm: '
read -r CONFIRM
[ "$CONFIRM" = "$VERSION" ] || die "not confirmed"

say "PyPI"
uv publish dist/* || die "PyPI upload failed"

say "registries"
docker tag "$IMAGE_GH:$VERSION" "$IMAGE_GH:latest"
docker tag "$IMAGE_GH:$VERSION" "$IMAGE_DH:$VERSION"
docker tag "$IMAGE_GH:$VERSION" "$IMAGE_DH:latest"
for ref in "$IMAGE_GH:$VERSION" "$IMAGE_GH:latest" "$IMAGE_DH:$VERSION" "$IMAGE_DH:latest"; do
  docker push "$ref" || die "push failed: $ref"
done

# LAST, because `mcp-publisher` validates that every package named in server.json
# exists. Publishing the manifest first advertises a version nobody can fetch.
say "MCP registry"
command -v mcp-publisher >/dev/null || die "mcp-publisher not on PATH — see .github/workflows/publish.yml"
mcp-publisher login github || die "mcp-publisher login failed"
mcp-publisher publish || die "mcp-publisher publish failed"

printf '\nPublished %s.\n' "$VERSION"
