#!/usr/bin/env bash
# Load guides into the hub this CDP Terminal is in, from a folder holding their Word
# documents and a manifest.json that gives each guide's details.
#
#   ./add_guides.sh [--dry-run] [--only <number>] [folder]   (./guides when none is given)
#
# It checks the whole manifest first, and loads nothing if a guide fails a check. It
# skips each guide the hub has already, by its SharePoint link, but has the hub send
# it to search again when search does not have it. It says how many it will load,
# skip and send, and asks you to type the environment's name first. `--dry-run` only
# says so. `--only` takes just that guide, by its number in the manifest. Each guide
# loaded is done once search has it. A run that stops part way can be run again. It
# needs mongosh, curl, aws, jq and sha256sum, and known_guides.js beside it.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
usage="Usage: add_guides.sh [--dry-run] [--only <number>] [folder]"
docx=application/vnd.openxmlformats-officedocument.wordprocessingml.document
# The upload screens fix the scheme year, so the manifest does not give it.
scheme_year=2026
details=(versionNumber sourceLink sha256 schemes owner goal requirements systems audience)

fail() {
  echo "$1" >&2
  exit 1
}

dry_run=false
only=
folder=$here/guides
while (($# > 0)); do
  case $1 in
    --dry-run) dry_run=true ;;
    --only)
      [[ ${2:-} =~ ^[1-9][0-9]*$ ]] || fail "$usage"
      only=$2
      shift
      ;;
    -*) fail "$usage" ;;
    *) folder=$1 ;;
  esac
  shift
done
[[ -d $folder ]] || fail "There is no folder $folder. Nothing was loaded."
folder=$(cd "$folder" && pwd)

# The environment from a host such as `name.dev.protected.cdp`, if it is one.
environment_of() {
  local host=$1 suffix=$2 rest
  if [[ $host == *".$suffix" ]]; then
    rest=${host%".$suffix"}
    echo "${rest##*.}"
  fi
}

[[ -n ${MONGO_URI:-} ]] || fail "Run this in a CDP Terminal of the guidance hub API: MONGO_URI is not set."
mongo_host=${MONGO_URI#*://}
mongo_host=${mongo_host%%[,/:]*}
environment=${ENVIRONMENT:-$(environment_of "$mongo_host" protected.cdp)}
[[ -n $environment ]] || fail "Cannot tell which environment this Terminal is in. Set ENVIRONMENT and run it again."

api=${HUB_API_BASE_URL:-https://rpa-ai-guidance-hub-api.$environment.cdp-int.defra.cloud}
uploader=${UPLOADER_BASE_URL:-https://cdp-uploader.$environment.cdp-int.defra.cloud}
search=${SEARCH_API_BASE_URL:-https://rpa-ai-guidance-hub-search.$environment.cdp-int.defra.cloud}
# Where the uploader calls the hub back, when that is not where this Terminal reaches it.
callback=${HUB_API_CALLBACK_BASE_URL:-$api}/guides/staging/callback
case $environment in
  dev) bucket=dev-rpa-ai-guidance-hub-source-docs-c63f2 ;;
  test) bucket=test-rpa-ai-guidance-hub-source-docs-6bf3a ;;
  perf-test) bucket=perf-test-rpa-ai-guidance-hub-source-docs-05244 ;;
  prod) bucket=prod-rpa-ai-guidance-hub-source-docs-75ee2 ;;
  *) bucket= ;;
esac
bucket=${SOURCE_DOCS_S3_BUCKET:-$bucket}
[[ -n $bucket ]] || fail "Cannot tell the source documents bucket of $environment. Set SOURCE_DOCS_S3_BUCKET and run it again."

# No request may hang the run: a document's upload takes the longest.
curl_seconds=${CURL_SECONDS:-60}
reply=$(mktemp)
headers=$(mktemp)
trap 'rm -f "$reply" "$headers"' EXIT
status=

# A path as curl's -F reads it inside double quotes: commas and semicolons stay part
# of the name, and only a backslash or a double quote needs a backslash before it.
form_path() {
  local path=${1//\\/\\\\}
  echo "${path//\"/\\\"}"
}

# Where USE_AUTH is on, the hub takes an STS web identity token made for it, from a
# role it knows: this Terminal's role is the API's own. A token lasts five minutes, so
# each request to the hub gets its own, from a file so it is on no command line. With
# none to be had, the request goes without, and the hub's answer says if it needs one.
hub_headers() {
  local token
  : >"$headers"
  token=$(aws sts get-web-identity-token --audience rpa_ai_guidance_hub_api \
    --signing-algorithm RS256 --query WebIdentityToken --output text 2>/dev/null) || token=
  if [[ -n $token ]]; then
    echo "Authorization: Bearer $token" >"$headers"
  fi
}

# Send a request, keep its reply in $reply and its HTTP status in $status.
request() {
  local method=$1 url=$2 data=${3:-}
  : >"$headers"
  if [[ $url == "$api"/* ]]; then
    hub_headers
  fi
  if [[ -n $data ]]; then
    status=$(curl -sS --max-time "$curl_seconds" -o "$reply" -w '%{http_code}' -X "$method" \
      -H @"$headers" -H 'Content-Type: application/json' --data "$data" "$url") || status=000
  else
    status=$(curl -sS --max-time "$curl_seconds" -o "$reply" -w '%{http_code}' -X "$method" \
      -H @"$headers" "$url") || status=000
  fi
}

# Whether search has a published version of guide $1: 0 when it has, 1 when it has
# not, and 2 when search does not answer. Search has no way to say so yet, so this asks
# it for the guide's matches of a word: it answers 404 when it has no published version.
# TODO RAI-346: ask search whether it has the guide, and which version, when it can say.
in_search() {
  local found
  found=$(curl -sS --max-time "$curl_seconds" -o /dev/null -w '%{http_code}' "$search/v1/documents/$1/matches?q=guide") || found=000
  case $found in
    200) return 0 ;;
    404) return 1 ;;
    *) return 2 ;;
  esac
}

# Wait until search has guide $1, or give up.
wait_for_search() {
  local check
  for ((check = 1; check <= ${SEARCH_CHECKS:-24}; check++)); do
    in_search "$1" && return 0
    sleep "${SEARCH_PAUSE:-5}"
  done
  return 1
}

plural() {
  local count=$1 one=$2 many=${3:-$2s}
  if ((count == 1)); then echo "1 $one"; else echo "$count $many"; fi
}

manifest=$folder/manifest.json
[[ -f $manifest ]] || fail "There is no manifest.json in $folder. Nothing was loaded."
jq -e '.guides | type == "array"' "$manifest" >/dev/null 2>&1 ||
  fail "$manifest is not a manifest: it has no list of guides. Nothing was loaded."

# Each guide's details, with the manifest's defaults under them: one JSON per line.
guides=$(jq -c '(.defaults // {}) as $defaults | .guides[] | $defaults + .' "$manifest")
count=$(jq '.guides | length' "$manifest")
((count > 0)) || fail "The manifest lists no guides. Nothing was loaded."
if [[ -n $only ]] && ((only > count)); then
  fail "The manifest has $count guides, so there is no guide $only. Nothing was loaded."
fi

# Check every guide before anything is loaded.
problems=()
canonical=()
declare -A first_with
number=0
while IFS= read -r guide; do
  number=$((number + 1))
  file=$(jq -r '.file // ""' <<<"$guide")
  named="Guide $number ($file)"
  for detail in "${details[@]}"; do
    if jq -e --arg d "$detail" '.[$d] | . == null or . == "" or . == []' <<<"$guide" >/dev/null; then
      problems+=("$named: it has no $detail.")
    fi
  done
  if ! jq -e '.versionNumber as $v | $v == null or $v == "" or ($v | type == "string" and test("^[0-9]+\\.[0-9]+$"))' <<<"$guide" >/dev/null; then
    problems+=("$named: its version number is not like 1.0.")
  fi
  if jq -e 'has("guideTitle") and (.guideTitle | tostring | test("^\\s*$"))' <<<"$guide" >/dev/null; then
    problems+=("$named: its title is blank.")
  fi
  if [[ -z $file || ! -f $folder/$file ]]; then
    problems+=("$named: the document is not in the folder.")
  elif [[ $(sha256sum <"$folder/$file" | cut -d ' ' -f 1) != "$(jq -r '.sha256 // ""' <<<"$guide")" ]]; then
    problems+=("$named: the document has changed since the manifest was made.")
  fi
  link=$(jq -r '.sourceLink // ""' <<<"$guide")
  canonical+=("")
  [[ -n $link ]] || continue
  request POST "$api/guides/source-link-checks" "$(jq -nc --arg link "$link" '{link: $link}')"
  [[ $status == 200 ]] || fail "The hub did not answer whether it takes guide $number's link (HTTP $status). Nothing was loaded."
  refusal=$(jq -r '.refusal // ""' "$reply")
  if [[ -n $refusal ]]; then
    problems+=("$named: the hub does not take its SharePoint link ($refusal).")
    continue
  fi
  link=$(jq -r .canonicalLink "$reply")
  canonical[number - 1]=$link
  if [[ -n ${first_with[$link]:-} ]]; then
    problems+=("$named: guide ${first_with[$link]} has the same SharePoint link.")
  else
    first_with[$link]=$number
  fi
done <<<"$guides"
if ((${#problems[@]} > 0)); then
  printf '%s\n' "${problems[@]}" "Nothing was loaded." >&2
  exit 1
fi

# The guides the hub has already, by the canonical links of their documents: each
# link with the ID of its guide.
links=$(printf '%s\n' "${canonical[@]}" | jq -Rnc '[inputs | select(. != "")]')
known=$(mongosh --quiet --eval "load(\"$HOME/.mongoshrc.js\"); const links = $links;
$(cat "$here/known_guides.js")" </dev/null | tail -n 1)

to_load=()
skipped=0
# The guides the hub has but search does not: their numbers, and their guide IDs.
unsearched=()
unsearched_ids=()
for ((number = 1; number <= count; number++)); do
  if [[ -n $only && $number != "$only" ]]; then continue; fi
  held=$(jq -r --arg link "${canonical[number - 1]}" '.[$link] // ""' <<<"$known")
  if [[ -z $held ]]; then
    to_load+=("$number")
    continue
  fi
  skipped=$((skipped + 1))
  in_search "$held" && continue
  (($? == 1)) || fail "Search did not answer whether it has guide $number. Nothing was loaded."
  unsearched+=("$number")
  unsearched_ids+=("$held")
done

if ((${#to_load[@]} == 0 && ${#unsearched[@]} == 0)); then
  echo "$environment has every guide in the manifest. Nothing to load."
  exit 0
fi

echo "Load guides into $environment from $manifest:"
echo "  $(plural "${#to_load[@]}" guide) to load"
echo "  $(plural "$skipped" guide) that $environment has already, to skip"
if ((${#unsearched[@]} > 0)); then
  echo "  $(plural "${#unsearched[@]}" guide) that $environment has but search does not, to send to search again"
fi

if $dry_run; then
  echo "Dry run: nothing was loaded."
  exit 0
fi

if ((${#to_load[@]} > 0)); then
  printf 'Type %s to load them: ' "$environment"
else
  printf 'Type %s to send them to search: ' "$environment"
fi
read -r typed || true
[[ -t 0 ]] || echo
if [[ $typed != "$environment" ]]; then
  echo "Nothing was loaded."
  exit 1
fi

checks=${LOAD_CHECKS:-120}
pause=${LOAD_PAUSE:-5}

# Wait until `jq -e "$2"` holds for the reply to GET $1, or give up.
wait_for() {
  local url=$1 test=$2 check
  for ((check = 1; check <= checks; check++)); do
    request GET "$url"
    if [[ $status == 200 ]] && jq -e "$test" "$reply" >/dev/null; then
      return 0
    fi
    sleep "$pause"
  done
  return 1
}

loaded=0
for number in "${to_load[@]}"; do
  guide=$(sed -n "${number}p" <<<"$guides")
  file=$(jq -r .file <<<"$guide")
  stopped() {
    fail "Could not load guide $number ($file): $1. Run it again to finish: guides already loaded are skipped."
  }
  echo "Loading guide $number of $count: $file"

  request POST "$uploader/initiate" "$(jq -nc --arg bucket "$bucket" \
    --arg callback "$callback" --arg type "$docx" \
    '{redirect: "/", s3Bucket: $bucket, callback: $callback, mimeTypes: [$type]}')"
  [[ $status == 2* ]] || stopped "the uploader did not start an upload (HTTP $status)"
  upload_id=$(jq -r .uploadId "$reply")

  # Sent where the upload screens send it: the uploader's answer names an address
  # for browsers, which this Terminal may not reach.
  status=$(curl -sS --max-time "$curl_seconds" -o "$reply" -w '%{http_code}' -F "file=@\"$(form_path "$folder/$file")\";type=$docx" \
    "$uploader/upload-and-scan/$upload_id") || status=000
  [[ $status == [23]* ]] || stopped "the uploader did not take the document (HTTP $status)"

  wait_for "$uploader/status/$upload_id" '.uploadStatus == "ready"' ||
    stopped "the uploader did not finish scanning it"
  file_status=$(jq -r '.form.file.fileStatus' "$reply")
  [[ $file_status == complete ]] || stopped "the uploader did not accept it ($file_status)"
  file_id=$(jq -r '.form.file.fileId' "$reply")
  filename=$(jq -r '.form.file.filename' "$reply")

  wait_for "$api/guides/staging/$file_id" '.parsingStatus == "complete" or .parsingStatus == "failed"' ||
    stopped "the hub did not finish reading it"
  if [[ $(jq -r .parsingStatus "$reply") != complete ]]; then
    stopped "the hub could not read it ($(jq -r '.parsingError // "no reason given"' "$reply"))"
  fi

  request POST "$api/guides" "$(jq -c --arg upload "$upload_id" --arg file "$file_id" \
    --arg filename "$filename" --argjson year "$scheme_year" '{
      source: {uploadId: $upload, fileId: $file, filename: $filename},
      metadata: {schemes, owner, goal, requirements, systems, audience, schemeYear: $year},
      versionNumber, sourceLink
    } + (if .guideTitle then {title: .guideTitle} else {} end)' <<<"$guide")"
  [[ $status == 20[02] ]] || stopped "the hub did not start saving it (HTTP $status: $(cat "$reply"))"

  wait_for "$api/guides/staging/$file_id" '.savingStatus == "complete" or .savingStatus == "failed"' ||
    stopped "the hub did not finish saving it"
  if [[ $(jq -r .savingStatus "$reply") != complete ]]; then
    stopped "the hub could not save it ($(jq -r '.saveError // "no reason given"' "$reply"))"
  fi
  guide_id=$(jq -r .documentId "$reply")
  echo "  Loaded as guide $guide_id"
  wait_for_search "$guide_id" ||
    stopped "the hub saved it as guide $guide_id, but search does not have it"
  loaded=$((loaded + 1))
done

echo "Loaded $(plural "$loaded" guide) into $environment. Skipped $skipped that $environment has already."
((${#unsearched[@]} > 0)) || exit 0

# The hub sends search every guide it has, as a save does. Search takes again only
# what it does not have, so this is safe while the hub is in use.
echo "Sending $(plural "${#unsearched[@]}" guide) to search again"
request POST "$api/admin/search-index/rebuild" '{"requestedBy":"add_guides.sh"}'
[[ $status == 2* ]] || fail "The hub did not send its guides to search (HTTP $status). Run it again to send them."
for i in "${!unsearched[@]}"; do
  number=${unsearched[i]}
  wait_for_search "${unsearched_ids[i]}" ||
    fail "Search still does not have guide $number ($(sed -n "${number}p" <<<"$guides" | jq -r .file)). Run it again to send it again."
done
echo "Sent $(plural "${#unsearched[@]}" guide) to search again. Search has each guide now."
