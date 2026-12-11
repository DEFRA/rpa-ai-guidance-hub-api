#!/usr/bin/env bash
# Build the guide data payload: one self-extracting shell script holding the scripts a
# developer runs in the CDP Terminal, to carry there through its Files tab.
#
#   scripts/pack_guide_data.sh [--guides <folder>] [output]
#
# The output is dist/unpack_guide_data.sh when none is given. With `--guides`, it
# also holds the folder's manifest.json and the documents it names, in `guides/`,
# for add_guides.sh.
#
# In the Terminal, `bash unpack_guide_data.sh [folder]` checks the payload's
# checksum, then extracts the scripts into the folder (the current one when none is
# given), and says how to run each. It needs only bash, sed, base64, tar and
# sha256sum. The payload is text.
set -euo pipefail

carried=(add_guides.sh add_guides.js remove_guide.sh remove_guide.js)

fail() {
  echo "$1" >&2
  exit 1
}

guides=
if [[ ${1:-} == --guides ]]; then
  [[ -n ${2:-} ]] || fail "Usage: pack_guide_data.sh [--guides <folder>] [output]"
  guides=$2
  shift 2
fi
here=$(cd "$(dirname "$0")" && pwd)
output=${1:-$(cd "$here/.." && pwd)/dist/unpack_guide_data.sh}

staging=$(mktemp -d)
built=$(mktemp)
trap 'rm -rf "$staging" "$built"' EXIT

for name in "${carried[@]}"; do
  cp -p "$here/$name" "$staging/$name"
done

holds=${carried[*]}
# Only what it carries, by name, and no folder: a folder in the archive would give
# the one it is unpacked into, or a guides/ already there, the mode of this one.
packed=("${carried[@]}")
if [[ -n $guides ]]; then
  [[ -f $guides/manifest.json ]] || fail "$guides has no manifest.json. Nothing was built."
  mkdir "$staging/guides"
  cp -p "$guides/manifest.json" "$staging/guides/"
  packed+=(guides/manifest.json)
  names=$(jq -r '.guides | if type == "array" then .[].file else error end' \
    "$guides/manifest.json" 2>/dev/null) ||
    fail "$guides/manifest.json has no list of guides. Nothing was built."
  documents=0
  while IFS= read -r name; do
    [[ -n $name ]] || continue
    [[ $name != */* ]] || fail "$name is in a folder of its own: put each document in $guides itself. Nothing was built."
    [[ -f $guides/$name ]] || fail "$guides has no $name, which its manifest names. Nothing was built."
    cp -p "$guides/$name" "$staging/guides/"
    packed+=("guides/$name")
    documents=$((documents + 1))
  done <<<"$names"
  holds="$holds, and guides/ with its manifest and $documents documents"
fi

encoded=$(tar -C "$staging" -czf - "${packed[@]}" | base64 -w 76)
checksum=$(printf '%s\n' "$encoded" | sha256sum | cut -d ' ' -f 1)
commit=$(git -C "$here" describe --always --dirty --abbrev=7 2>/dev/null || echo unknown)

{
  echo '#!/usr/bin/env bash'
  echo "# Built $(date -u +%Y-%m-%dT%H:%MZ) from commit $commit. Holds: $holds"
  echo '# Run: bash <this file> [folder]'
  echo "CHECKSUM=$checksum"
  cat <<'EXTRACT'
set -euo pipefail
target=${1:-.}
payload=$(sed '1,/^__PAYLOAD__$/d' "$0")
if [[ $(printf '%s\n' "$payload" | sha256sum | cut -d ' ' -f 1) != "$CHECKSUM" ]]; then
  echo "The payload's checksum does not match: it changed after it was built. Nothing was extracted." >&2
  exit 1
fi
sed -n '2s/^# //p' "$0"
mkdir -p "$target"
printf '%s\n' "$payload" | base64 -d | tar -xzf - -C "$target"
for script in "$target"/*.sh; do
  if [[ -e $script && ! $script -ef $0 ]]; then echo "Run: $script"; fi
done
exit 0
__PAYLOAD__
EXTRACT
  printf '%s\n' "$encoded"
} >"$built"

mkdir -p "$(dirname "$output")"
mv "$built" "$output"
chmod 755 "$output"
echo "Built $output"
