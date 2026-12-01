#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# A change that reaches a user needs a version they can ask for.
#
# npm does not let a published version be republished. So anything inside the
# tarball — and that includes README.md, which package.json's `files` allowlist
# names explicitly — can only reach anyone through a new version. A pull request
# that improves the README and leaves the version alone is not a small omission:
# the improvement is simply never delivered, and nothing anywhere says so. The
# next person reads the README on the registry, sees the old text, and has no
# way to tell it apart from a README nobody has written yet.
#
# The inverse error is the one worth avoiding here too. Demanding a bump for a
# CI tweak or a test fixture trains people to bump without asking why, and a
# version that moves for reasons users cannot observe stops meaning anything.
#
# So the gate asks one question: COULD THIS CHANGE REACH A USER? It answers it
# from package.json's own `files` declaration rather than a second list kept by
# hand, because a second list is a thing that drifts — which is the defect this
# repository keeps finding in other forms.
#
# NOT the engine packages. `@axiomcode/engine-<os>-<cpu>` is named by ENGINE_ID,
# a sha256 over the Soufflé version and the rule text and nothing else (see
# graph/pipeline/run-souffle.sh). A README cannot move it, and a rule change
# moves it whether or not anyone bumps anything. That gate is already correct
# and this script must not second-guess it.
#
# Usage: version-gate.sh <base-ref>        e.g. version-gate.sh origin/main
#        VERSION_GATE=off  skips the check (for a branch that is not yet publishing)
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail

[ "${VERSION_GATE:-on}" = off ] && { echo "version gate: off"; exit 0; }

base="${1:?usage: version-gate.sh <base-ref>}"
root="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$root" || exit 1

git rev-parse --verify --quiet "$base" >/dev/null || {
  echo "::error::version-gate: no such ref: $base"; exit 1; }

head_version="$(node -p "require('./package.json').version" 2>/dev/null)"
base_version="$(git show "$base:package.json" 2>/dev/null | node -p "JSON.parse(require('fs').readFileSync(0,'utf8')).version" 2>/dev/null)"

[ -n "$head_version" ] && [ -n "$base_version" ] || {
  echo "::error::version-gate: could not read the version on both sides"; exit 1; }

# Every manifest that repeats the version has to agree with package.json, bump
# or no bump — a plugin manifest left behind reports a version nobody can install.
node .github/scripts/version.mjs check || exit 1

# A bump was made. It has to move forward, and it cannot name a version that was
# already released: npm refuses the publish, and the tag would point at two trees.
if [ "$head_version" != "$base_version" ]; then
  if ! node -e '
    const p = (v) => { const [core, pre] = v.split("-"); return [...core.split(".").map(Number), pre]; };
    const [a, b] = process.argv.slice(1).map(p);
    for (let i = 0; i < 3; i++) if (a[i] !== b[i]) process.exit(b[i] > a[i] ? 0 : 1);
    // same x.y.z: a release outranks its prereleases, prereleases compare as strings
    if (a[3] === undefined) process.exit(1);
    if (b[3] === undefined) process.exit(0);
    process.exit(b[3] > a[3] ? 0 : 1);
  ' "$base_version" "$head_version"; then
    echo "::error::version-gate: $head_version does not come after $base_version"
    exit 1
  fi
  if git rev-parse --verify --quiet "refs/tags/v$head_version" >/dev/null \
     || git ls-remote --exit-code --tags origin "refs/tags/v$head_version" >/dev/null 2>&1; then
    echo "::error::version-gate: v$head_version is already tagged — it has been released. Bump again."
    exit 1
  fi
  echo "version: $base_version -> $head_version"
  exit 0
fi

# What reaches a user is what npm packs: package.json's `files` allowlist, minus
# its negations, plus package.json itself (its description is the registry page).
# Read from the file so the two cannot disagree. Anything the allowlist does not
# name (tests/, CI configuration, scratch docs) is never packed and needs no bump.
reaches_a_user_filter() {
  node -e '
    const files = require("./package.json").files || [];
    const rx = (e) => {
      const dir = e.endsWith("/"), body = dir ? e.slice(0, -1) : e;
      const src = body.split(/(\*\*\/|\*\*|\*)/).map((t) =>
        t === "**/" ? "(?:.*/)?" : t === "**" ? ".*" : t === "*" ? "[^/]*" : t.replace(/[.+?^${}()|[\]\\]/g, "\\$&")).join("");
      // a name without a trailing slash may be a file or a directory, as npm reads it
      return new RegExp("^" + src + (dir ? "/" : "(?:$|/)"));
    };
    const keep = files.filter((e) => !e.startsWith("!")).map(rx);
    const drop = files.filter((e) => e.startsWith("!")).map((e) => rx(e.slice(1)));
    const lines = require("fs").readFileSync(0, "utf8").split("\n").filter(Boolean);
    const packed = (p) => keep.some((r) => r.test(p)) && !drop.some((r) => r.test(p));
    // npm also packs the README, LICENSE and CHANGELOG beside every package.json it packs
    const beside = (p) => { const m = p.match(/^(.*\/)?(?:README|LICEN[CS]E|CHANGELOG)[^/]*$/i);
      return m !== null && packed((m[1] || "") + "package.json"); };
    for (const p of lines) if (p === "package.json" || packed(p) || beside(p)) console.log(p);
  '
}

# The base's version has not been released yet: nothing has shipped under it, so
# this change simply joins that release. The gate starts to bite at the tag.
if ! git rev-parse --verify --quiet "refs/tags/v$base_version" >/dev/null \
   && ! git ls-remote --exit-code --tags origin "refs/tags/v$base_version" >/dev/null 2>&1; then
  echo "version $base_version is not released yet (no tag v$base_version); this change ships in it"
  exit 0
fi

shipped=()
while IFS= read -r p; do
  [ -n "$p" ] && shipped+=("$p")
done < <(git diff --name-only "$base"...HEAD | reaches_a_user_filter)

if [ ${#shipped[@]} -eq 0 ]; then
  echo "version $head_version unchanged; nothing in this change reaches a published artefact"
  exit 0
fi

echo "::error::version-gate: package.json is still $head_version, but ${#shipped[@]} changed file(s) reach a user"
printf '  %s\n' "${shipped[@]:0:20}"
[ ${#shipped[@]} -gt 20 ] && echo "  … and $(( ${#shipped[@]} - 20 )) more"
cat <<'WHY'

npm will not republish a version, so none of the above can be delivered under
0.x.y once 0.x.y is out. A docs-only change is still a delivery: README.md is in
the `files` allowlist and `description` is the registry page, so both reach users
and both want a patch bump — nothing larger.

If this change genuinely reaches nobody, it belongs outside package.json's
`files` allowlist (or under one of its negations), and the gate will say so on its own.
WHY
exit 1
