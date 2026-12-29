#!/usr/bin/env bash
# Build and publish an Overtone release from this machine (no GitHub Actions).
#
# Usage: ./scripts/release.sh <X.Y.Z> [--notes-file <path> | --notes <text>] [--dry-run]
#
# Without --notes or --notes-file, the release notes are the version's section in CHANGELOG.md; otherwise that section
# is written from them. The result is dist/overtone-vX.Y.Z.tar.gz (including the built GUI) and dist/latest.json, which
# installed instances read from https://github.com/unmutesystems/overtone/releases/latest/download/latest.json.
#
# --dry-run tests and builds the same files, then restores the sources: no commit, tag, push, or release. The version
# may then be omitted, which means the current one.
#
# PYTHON selects the interpreter, which needs Overtone's dependencies and pytest.
set -euo pipefail

REPO="unmutesystems/overtone"
MANIFEST_URL="https://github.com/$REPO/releases/latest/download/latest.json"
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
VERSIONED_FILES=(
  pyproject.toml
  src/overtone/__init__.py
  web/package.json
  web/package-lock.json
  CHANGELOG.md
  src/overtone/assets/CHANGELOG.md
)

die() {
  echo "error: $*" >&2
  exit 1
}
usage() {
  sed -n 's/^# \{0,1\}//; 4,13p' "${BASH_SOURCE[0]}"
}
step() {
  echo "==> $*"
}

VERSION=""
NOTES=""
NOTES_GIVEN=0
DRY_RUN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --notes | --notes-file)
      [ $# -ge 2 ] || die "$1 needs a value"
      [ "$NOTES_GIVEN" = 0 ] || die "use only one of --notes and --notes-file"
      if [ "$1" = "--notes" ]; then NOTES=$2; else NOTES=$(cat -- "$2"); fi
      [ -n "${NOTES//[[:space:]]/}" ] || die "the release notes are empty"
      NOTES_GIVEN=1
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    -*) die "unknown option: $1" ;;
    *)
      [ -z "$VERSION" ] || die "unexpected argument: $1"
      VERSION=$1
      shift
      ;;
  esac
done

cd "$ROOT"
if [ -z "${PYTHON:-}" ]; then
  PYTHON=python3
  for candidate in "$ROOT/.venv/bin/python" "$HOME/.local/share/overtone/venv/bin/python"; do
    if [ -x "$candidate" ]; then
      PYTHON=$candidate
      break
    fi
  done
fi
export PYTHONPATH="$ROOT/src" PYTHONDONTWRITEBYTECODE=1
"$PYTHON" -c "import pytest, overtone.updater" || die "$PYTHON lacks Overtone's dependencies or pytest; set PYTHON"

CURRENT=$("$PYTHON" -c "import overtone; print(overtone.__version__)")
if [ -z "$VERSION" ]; then
  [ "$DRY_RUN" = 1 ] || {
    usage >&2
    exit 2
  }
  VERSION=$CURRENT
fi
[[ "$VERSION" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || die "not a version of the form X.Y.Z: $VERSION"
"$PYTHON" -c 'import sys; from overtone.updater import compare_versions as c; sys.exit(c(*sys.argv[1:]) < 0)' \
  "$VERSION" "$CURRENT" || die "$VERSION is older than the current version $CURRENT"
TAG="v$VERSION"

command -v npm >/dev/null || die "npm is required to build the GUI"
if [ "$DRY_RUN" = 0 ]; then
  command -v gh >/dev/null || die "gh is required to publish"
  gh auth status >/dev/null 2>&1 || die "gh is not logged in; run 'gh auth login'"
  [ "$(git branch --show-current)" = main ] || die "releases are made from the main branch"
  [ -z "$(git status --porcelain)" ] || die "the working tree is not clean"
  git var GIT_COMMITTER_IDENT >/dev/null || die "git has no user.name and user.email to commit with"
  git fetch --quiet --tags origin main
  git merge-base --is-ancestor FETCH_HEAD HEAD || die "main is behind origin/main; pull first"
  ! git rev-parse --quiet --verify "refs/tags/$TAG" >/dev/null || die "tag $TAG already exists"
fi

WORK=$(mktemp -d "${TMPDIR:-/tmp}/overtone-release.XXXXXX")
RESTORE=1
finish() {
  if [ "$RESTORE" = 1 ]; then
    for file in "${VERSIONED_FILES[@]}"; do
      if [ -f "$WORK/original/$file" ]; then cp -p "$WORK/original/$file" "$ROOT/$file"; fi
    done
    # A failed commit leaves the new versions staged. (A dry run stages nothing, and may start from a dirty index.)
    if [ "$DRY_RUN" = 0 ]; then git reset --quiet -- "${VERSIONED_FILES[@]}"; fi
  fi
  rm -rf "$WORK"
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
for file in "${VERSIONED_FILES[@]}"; do
  mkdir -p "$WORK/original/$(dirname "$file")"
  cp -p "$file" "$WORK/original/$file"
done

step "Setting version $VERSION"
printf '%s' "$NOTES" >"$WORK/notes-given.md"
"$PYTHON" - "$VERSION" "$WORK/notes-given.md" "$WORK/notes.md" <<'PY'
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from overtone.updater import parse_changelog

version, given_path, notes_path = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])


def substitute(path, pattern, count=1):
    text = Path(path).read_text(encoding="utf-8")
    text, found = re.subn(pattern, lambda m: f"{m[1]}{version}{m[2]}", text, count=count, flags=re.MULTILINE)
    if found != count:
        sys.exit(f"error: no version found in {path}")
    Path(path).write_text(text, encoding="utf-8")


substitute("pyproject.toml", r'^(version = ")[^"]*(")')
substitute("src/overtone/__init__.py", r'^(__version__ = ")[^"]*(")')
substitute("web/package.json", r'^(  "version": ")[^"]*(")')
# The package itself appears twice at the top of the lock file; the rest are dependencies.
substitute("web/package-lock.json", r'^((?:  |      )"version": ")[^"]*(")', count=2)

changelog = Path("CHANGELOG.md")
text = changelog.read_text(encoding="utf-8")
notes = given_path.read_text(encoding="utf-8").strip()
if not notes:
    notes = next((r["notes"] for r in parse_changelog(text) if r["version"] == version), "")
    if not notes:
        sys.exit(f"error: CHANGELOG.md has no notes for {version}; add a section, or use --notes or --notes-file")
if re.search(r"^## ", notes, re.MULTILINE):
    sys.exit("error: '## ' headings separate the versions in CHANGELOG.md; use '### ' within release notes")
section = f"## [{version}] - {datetime.now(timezone.utc):%Y-%m-%d}\n\n{notes}\n"
existing = re.search(rf"^## \[?v?{re.escape(version)}\]?(?=\s).*?(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
first = re.search(r"^## ", text, re.MULTILINE)
start, end = existing.span() if existing else (first.start(), first.start()) if first else (len(text), len(text))
tail = text[end:]
changelog.write_text(text[:start].rstrip("\n") + "\n\n" + section + (f"\n{tail}" if tail else ""), encoding="utf-8")
if next(r["notes"] for r in parse_changelog(changelog.read_text(encoding="utf-8")) if r["version"] == version) != notes:
    sys.exit("error: could not update CHANGELOG.md")
shutil.copyfile(changelog, "src/overtone/assets/CHANGELOG.md")
notes_path.write_text(notes + "\n", encoding="utf-8")
PY

step "Running the tests and building the GUI"
# They are independent (nothing in the tests reads web/), so they run side by side.
(
  cd web
  if [ ! -d node_modules ]; then npm ci --no-audit --no-fund; fi
  npm run build
) >"$WORK/web.log" 2>&1 &
web_pid=$!
tests_ok=1
"$PYTHON" -m pytest -q || tests_ok=0
web_ok=1
wait "$web_pid" || web_ok=0
tail -n 15 "$WORK/web.log"
[ "$tests_ok" = 1 ] || die "the tests failed"
[ "$web_ok" = 1 ] || {
  cat "$WORK/web.log" >&2
  die "the GUI build failed"
}
[ -f src/overtone/web_dist/index.html ] || die "the GUI build produced no index.html"

step "Building dist/overtone-$TAG.tar.gz and dist/latest.json"
# The previous manifest carries the release history. It is a CDN file, so no GitHub API call is involved.
curl -fsSL --max-time 30 -o "$WORK/previous.json" "$MANIFEST_URL" 2>/dev/null ||
  echo "No previous latest.json; taking the release history from CHANGELOG.md."
git ls-files -z -- pyproject.toml README.md LICENSE CHANGELOG.md install.sh src tests >"$WORK/files"
"$PYTHON" - "$VERSION" "$REPO" "$WORK/files" "$WORK/previous.json" <<'PY'
import gzip
import hashlib
import json
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

from overtone.updater import UpdateError, compare_versions, parse_changelog, parse_manifest

version, repo, files_path, previous_path = sys.argv[1], sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4])
tag = f"v{version}"
releases_url = f"https://github.com/{repo}/releases"
archive = Path("dist") / f"overtone-{tag}.tar.gz"
archive.parent.mkdir(exist_ok=True)

files = {Path(name) for name in files_path.read_text(encoding="utf-8").split("\0") if name}
files |= {path for path in Path("src/overtone/web_dist").rglob("*") if path.is_file()}
with archive.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw) as zipped:
    with tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in sorted(files):
            if path.is_symlink():
                sys.exit(f"error: {path} is a symlink, which the updater rejects")
            info = tarfile.TarInfo(f"overtone-{tag}/{path.as_posix()}")
            info.size = path.stat().st_size
            info.mode = 0o755 if path.stat().st_mode & 0o100 else 0o644
            info.mtime = int(time.time())
            with path.open("rb") as source:
                tar.addfile(info, source)

changelog = {r["version"]: r for r in parse_changelog(Path("CHANGELOG.md").read_text(encoding="utf-8"))}
latest = {
    "version": version,
    "tag": tag,
    "published_at": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
    "notes": changelog.pop(version)["notes"],
    "release_url": f"{releases_url}/tag/{tag}",
}
history = {}
if previous_path.exists():
    try:
        history = {r["version"]: r for r in parse_manifest(json.loads(previous_path.read_text(encoding="utf-8")))["releases"]}
    except (ValueError, UpdateError) as exc:
        print(f"warning: ignoring the previous latest.json: {exc}", file=sys.stderr)
for release in changelog.values():
    history.setdefault(release["version"], {**release, "release_url": f"{releases_url}/tag/{release['tag']}"})
# A newer version there would mean that this release is not the latest one.
if newer := [v for v in history if compare_versions(v, version) > 0]:
    sys.exit(f"error: a newer release than {version} exists: {', '.join(newer)}")
history.pop(version, None)

manifest = {
    **latest,
    "asset_url": f"{releases_url}/download/{tag}/{archive.name}",
    "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
    "releases": [latest, *history.values()][:20],
}
manifest["releases"] = parse_manifest(manifest)["releases"]  # Validated and sorted as an installed instance does.
Path("dist/latest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
print(f"{archive}: {archive.stat().st_size:,} bytes, {len(files)} files, sha256 {manifest['sha256']}")
print(f"dist/latest.json: {len(manifest['releases'])} release(s)")
PY

if [ "$DRY_RUN" = 1 ]; then
  step "Dry run: nothing was committed, tagged, pushed, or published"
  exit 0
fi

step "Publishing $TAG"
git add -- "${VERSIONED_FILES[@]}"
if ! git diff --cached --quiet; then
  git commit --quiet -m "chore(release): $TAG"
fi
RESTORE=0
git tag -a "$TAG" -m "Overtone $TAG"
git push --atomic origin main "refs/tags/$TAG" ||
  die "push failed; undo locally with 'git tag -d $TAG' (and 'git reset --hard HEAD~1' if a release commit was made)"
cp "$WORK/notes.md" "dist/notes-$TAG.md"
publish=(gh release create "$TAG" --repo "$REPO" --verify-tag --latest --title "Overtone $TAG"
  --notes-file "dist/notes-$TAG.md" "dist/overtone-$TAG.tar.gz" dist/latest.json)
"${publish[@]}" || {
  echo "The tag is pushed, but the release was not created. Retry with:" >&2
  printf ' %q' "${publish[@]}" >&2
  echo >&2
  exit 1
}
step "Released https://github.com/$REPO/releases/tag/$TAG"
