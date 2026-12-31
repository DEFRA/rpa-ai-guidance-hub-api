#!/usr/bin/env bash
# Remove a guide, and everything that refers to it, from the hub this CDP Terminal is
# in: its search entries, its files, its records, and each user's pins, case
# bookmarks and recently opened entries for it.
#
#   ./remove_guide.sh [--dry-run] <address of the guide's page>
#
# It says what it will remove and asks you to type the environment's name first. It
# waits, for up to two minutes, until search no longer finds the guide.
# `--dry-run` only says what it would remove. A run that stops part way can be run
# again. It needs mongosh, curl, aws and jq, and remove_guide.js beside it.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
usage="Usage: remove_guide.sh [--dry-run] <address of the guide's page>"
uuid='^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'

fail() {
  echo "$1" >&2
  exit 1
}

dry_run=false
address=
for arg in "$@"; do
  if [[ $arg == --dry-run ]]; then
    dry_run=true
  else
    [[ -z $address ]] || fail "$usage"
    address=$arg
  fi
done
if (($# == 0)) || [[ $# == 1 && $dry_run == true ]]; then
  echo "$usage" >&2
  exit 2
fi

# The environment from a host such as `name.dev.cdp-int.defra.cloud`, if it is one.
environment_of() {
  local host=$1 suffix=$2 rest
  if [[ $host == *".$suffix" ]]; then
    rest=${host%".$suffix"}
    echo "${rest##*.}"
  fi
}

# The id after `/guides/` in the address's path, or the address itself if it is an id.
guide_id_in() {
  local given=${1,,} path segment found=false
  if [[ $given =~ $uuid ]]; then
    echo "$given"
    return
  fi
  path=${given#*://}
  path=${path#*/}
  path=${path%%[?#]*}
  IFS=/ read -ra segments <<<"$path"
  for segment in "${segments[@]}"; do
    if $found; then
      if [[ $segment =~ $uuid ]]; then echo "$segment"; fi
      return 0
    fi
    if [[ $segment == guides ]]; then found=true; fi
  done
}

[[ -n ${MONGO_URI:-} ]] || fail "Run this in a CDP Terminal of the guidance hub API: MONGO_URI is not set."

guide=$(guide_id_in "$address")
[[ -n $guide ]] || fail "\"$address\" is not the address of a guide's page."

mongo_host=${MONGO_URI#*://}
mongo_host=${mongo_host%%[,/:]*}
environment=${ENVIRONMENT:-$(environment_of "$mongo_host" protected.cdp)}
[[ -n $environment ]] || fail "Cannot tell which environment this Terminal is in. Set ENVIRONMENT and run it again."

address_host=${address,,}
address_host=${address_host#*://}
address_host=${address_host%%[/?#]*}
address_host=${address_host##*@}
address_host=${address_host%%:*}
address_host=${address_host%.}
address_environment=$(environment_of "$address_host" cdp-int.defra.cloud)
if [[ -n $address_environment && $address_environment != "$environment" ]]; then
  fail "That guide is in $address_environment, but this Terminal is in $environment."
fi

search=${SEARCH_API_BASE_URL:-https://rpa-ai-guidance-hub-search.$environment.cdp-int.defra.cloud}

# The Terminal's ~/.mongoshrc.js connects mongosh to the service's database, but
# mongosh reads it only when it starts interactively, so load it first.
run_js() {
  mongosh --quiet --eval "load(\"$HOME/.mongoshrc.js\"); const guideId = \"$guide\", mode = \"$1\", planned = ${2:-null};
$(cat "$here/remove_guide.js")" | tail -n 1
}

plural() {
  local count=$1 one=$2 many=${3:-$2s}
  if ((count == 1)); then echo "1 $one"; else echo "$count $many"; fi
}

plan=$(run_js plan)
if [[ $(jq -r .found <<<"$plan") != true ]]; then
  echo "$environment has no guide $guide. Nothing to remove."
  exit 0
fi

title=$(jq -r '.title // "(no title)"' <<<"$plan")
count() { jq -r ".counts.$1" <<<"$plan"; }
echo "Remove \"$title\" from $environment:"
versions=$(count versions)
echo "  $(plural "$versions" version), with $( ((versions == 1)) && echo its || echo their) files and search entries"
echo "  $(plural "$(count linkChoices)" "link choice")"
echo "  $(plural "$(count pins)" pin), $(plural "$(count bookmarks)" "case bookmark") and $(count recentlyOpened) recently opened"

if $dry_run; then
  echo "Dry run: nothing was removed."
  exit 0
fi

printf 'Type %s to remove it: ' "$environment"
read -r typed || true
[[ -t 0 ]] || echo
if [[ $typed != "$environment" ]]; then
  echo "Nothing was removed."
  exit 1
fi

again="Run it again to finish: nothing after this step was removed."
# No request to search may hang the run.
curl_seconds=${CURL_SECONDS:-10}
for version in $(jq -r '.versionIds[]' <<<"$plan"); do
  curl -fsS --max-time "$curl_seconds" -o /dev/null -X DELETE "$search/documents/$guide/versions/$version" ||
    fail "Could not remove version $version from search. $again"
done
# Search removes in the background. It answers 404 here once no published
# version of the guide is indexed: the only kind users can find.
# TODO RAI-346: ask search whether it has the guide, and which version, when it can say.
checks=${SEARCH_CHECKS:-24}
gone=false
for ((check = 1; check <= checks; check++)); do
  status=$(curl -sS --max-time "$curl_seconds" -o /dev/null -w '%{http_code}' "$search/v1/documents/$guide/matches?q=guide" || true)
  if [[ $status == 404 ]]; then
    gone=true
    break
  fi
  sleep "${SEARCH_PAUSE:-5}"
done
$gone || fail "Search still has it. $again"
echo "Search no longer has it."
saved="Someone saved a version of the guide while it was being removed. Run it again to remove that too."
# A version saved since the plan keeps its files: check before any go.
[[ $(run_js plan | jq -c .versionIds) == "$(jq -c .versionIds <<<"$plan")" ]] || fail "$saved"
for folder in $(jq -r '.folders[]' <<<"$plan"); do
  aws s3 rm --recursive --quiet "$folder" || fail "Could not remove the files in $folder. $again"
done
removed=$(run_js remove "$(jq -c .versionIds <<<"$plan")")
[[ $(jq -r .found <<<"$removed") == true ]] || fail "Could not remove the records. $again"
[[ $(jq -r '.changed // false' <<<"$removed") != true ]] ||
  fail "$saved"

echo "Removed \"$title\" from $environment."
