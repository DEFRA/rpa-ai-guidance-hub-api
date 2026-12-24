#!/usr/bin/env bash
# Build the guide data payload: one self-extracting shell script holding the scripts a
# developer runs in the CDP Terminal, to carry there through its Files tab.
#
#   scripts/build_payload.sh [output]      (dist/manage-guide-data.sh when none is given)
#
# In the Terminal, `bash manage-guide-data.sh [folder]` checks the payload's
# checksum, then extracts the scripts into the folder (the current one when none is
# given), and says how to run each. It needs only bash, sed, base64, tar and
# sha256sum. The payload is text.
set -euo pipefail

carried=(remove_guide.sh remove_guide.js)

here=$(cd "$(dirname "$0")" && pwd)
output=${1:-$(cd "$here/.." && pwd)/dist/manage-guide-data.sh}

staging=$(mktemp -d)
built=$(mktemp)
trap 'rm -rf "$staging" "$built"' EXIT

for name in "${carried[@]}"; do
  cp -p "$here/$name" "$staging/$name"
done

encoded=$(tar -C "$staging" -czf - "${carried[@]}" | base64 -w 76)
checksum=$(printf '%s\n' "$encoded" | sha256sum | cut -d ' ' -f 1)
commit=$(git -C "$here" describe --always --dirty --abbrev=7 2>/dev/null || echo unknown)

{
  echo '#!/usr/bin/env bash'
  echo "# Built $(date -u +%Y-%m-%dT%H:%MZ) from commit $commit. Holds: ${carried[*]}"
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
