#!/usr/bin/env bash
# Fail when a workflow or local action uses an unsupported Node runtime.
set -euo pipefail

# Chia-Network/actions keeps its actions at the repository root (for example
# ./setup-python), outside .github/actions, so this scan does not cover it.
repository="${GITHUB_REPOSITORY:-}"
if [[ "${repository,,}" == "chia-network/actions" ]]; then
  echo "::notice::Node runtime check skipped for $repository"
  exit 0
fi

max_composite_depth=10

unsupported_runtime() {
  case "$1" in node12 | node16 | node20) return 0 ;; esac
  return 1
}

join_files() {
  local joined="" file
  while IFS= read -r file; do
    [[ -z "$file" ]] && continue
    joined+="${joined:+, }$file"
  done <<<"$1"
  printf '%s' "$joined"
}

action_key() {
  local owner="$1" repo="$2" path="$3" ref="$4"
  owner="${owner,,}"
  repo="${repo,,}"
  while [[ "$path" == */ ]]; do
    path="${path%/}"
  done
  printf '%s/%s%s@%s' "$owner" "$repo" "${path:+/$path}" "$ref"
}

parse_action() {
  local action="$1" slug ref owner rest repo path
  slug="${action%@*}"
  ref="${action##*@}"
  owner="${slug%%/*}"
  rest="${slug#*/}"
  if [[ "$owner" == "$slug" || -z "$owner" || -z "$rest" ]]; then
    return 1
  fi
  repo="${rest%%/*}"
  path=""
  [[ "$rest" == */* ]] && path="${rest#*/}"
  while [[ "$path" == */ ]]; do
    path="${path%/}"
  done
  parsed_owner="$owner"
  parsed_repo="$repo"
  parsed_path="$path"
  parsed_ref="$ref"
}

hit=0
declare -A files_for=()
declare -A manifest_cache=()
declare -A fetched_cache=()
declare -A runtime_cache=()
declare -A nested_cache=()
declare -A seen_in_scan=()
declare -A reported_errors=()

fetch_manifest() {
  local owner="$1" repo="$2" path="$3" ref="$4" key manifest="" name runtime
  key=$(action_key "$owner" "$repo" "$path" "$ref")
  if [[ -n "${fetched_cache[$key]:-}" ]]; then
    return 0
  fi
  fetched_cache[$key]=1
  for name in action.yml action.yaml; do
    if manifest=$(gh api "repos/$owner/$repo/contents/${path:+$path/}$name?ref=$ref" -H 'Accept: application/vnd.github.raw' 2>/dev/null); then
      break
    fi
    manifest=""
  done
  manifest_cache[$key]="$manifest"
  if [[ -n "$manifest" ]]; then
    runtime=$(printf '%s\n' "$manifest" | yq -r '.runs.using // ""')
    runtime_cache[$key]="$runtime"
    if [[ "$runtime" == composite ]]; then
      nested_cache[$key]=$(printf '%s\n' "$manifest" | yq -r '[(.runs.steps // [])[] | .uses | select(. != null)] | .[]')
    fi
  fi
  return 0
}

process_action() {
  local action="$1" files="$2" chain="$3" chain_keys="$4" depth="$5" nested="$6"
  local owner repo path ref key runtime file parent_chain
  if ! parse_action "$action"; then
    if ((nested)); then
      parent_chain="$chain"
      if [[ "$parent_chain" == *" -> "* ]]; then
        parent_chain="${parent_chain% -> *}"
      fi
      echo "::warning::Unable to parse $action used in $parent_chain"
    else
      echo "::warning::Unable to parse $action used in $(join_files "$files")"
    fi
    return 0
  fi
  owner="$parsed_owner"
  repo="$parsed_repo"
  path="$parsed_path"
  ref="$parsed_ref"
  key=$(action_key "$owner" "$repo" "$path" "$ref")
  fetch_manifest "$owner" "$repo" "$path" "$ref"
  if [[ -z "${manifest_cache[$key]:-}" ]]; then
    if ((nested)); then
      parent_chain="$chain"
      if [[ "$parent_chain" == *" -> "* ]]; then
        parent_chain="${parent_chain% -> *}"
      fi
      echo "::warning::Unable to resolve $action used in $parent_chain"
    else
      echo "::warning::Unable to resolve $action used in $(join_files "$files")"
    fi
    return 0
  fi
  runtime="${runtime_cache[$key]}"
  if unsupported_runtime "$runtime"; then
    if [[ -z "${reported_errors[$key]:-}" ]]; then
      reported_errors[$key]=1
      while IFS= read -r file; do
        [[ -z "$file" ]] && continue
        if ((nested)); then
          echo "::error file=$file::Action $action uses unsupported Node runtime $runtime (via $chain)"
        else
          echo "::error file=$file::Action $action uses unsupported Node runtime $runtime"
        fi
      done <<<"$files"
      hit=1
    fi
  fi
  if [[ "$runtime" == composite ]]; then
    check_composite "$owner" "$repo" "$ref" "$key" "$files" "$chain" "$chain_keys" "$depth"
  fi
}

check_composite() {
  local owner="$1" repo="$2" ref="$3" key="$4" files="$5" chain="$6" chain_keys="$7" depth="$8"
  local child child_chain child_depth child_key keys seen_depth
  keys="$chain_keys -> $key"
  while IFS= read -r child; do
    child="${child%$'\r'}"
    [[ -z "$child" ]] && continue
    [[ "$child" == docker://* ]] && continue
    [[ "${child%@*}" == */.github/workflows/* ]] && continue
    if [[ "$child" == ./* || "$child" == . ]]; then
      continue
    fi
    if [[ "$child" == '$/'* ]]; then
      child="${child#'$/'}"
      while [[ "$child" == /* ]]; do
        child="${child#/}"
      done
      while [[ "$child" == */ ]]; do
        child="${child%/}"
      done
      child="${owner}/${repo}${child:+/$child}@${ref}"
    fi
    [[ "$child" != *@* ]] && continue
    child_depth=$((depth + 1))
    if ((child_depth > max_composite_depth)); then
      echo "::warning::Composite nesting deeper than $max_composite_depth levels at $chain"
      continue
    fi
    child_key=""
    if parse_action "$child"; then
      child_key=$(action_key "$parsed_owner" "$parsed_repo" "$parsed_path" "$parsed_ref")
    fi
    if [[ -n "$child_key" && "$keys -> " == *" -> $child_key -> "* ]]; then
      echo "::warning::Skipping circular composite reference $child (via $chain)"
      continue
    fi
    if [[ -n "$child_key" ]]; then
      seen_depth="${seen_in_scan[$child_key]:-}"
      if [[ -n "$seen_depth" && "$seen_depth" -le "$child_depth" ]]; then
        continue
      fi
      seen_in_scan[$child_key]="$child_depth"
    fi
    child_chain="$chain -> $child"
    process_action "$child" "$files" "$child_chain" "$keys" "$child_depth" 1
  done <<<"${nested_cache[$key]:-}"
}

files="$(
  if [ -d .github/workflows ]; then
    find .github/workflows -maxdepth 1 -type f \( -name '*.yml' -o -name '*.yaml' \) || exit
  fi
  if [ -d .github/actions ]; then
    find .github/actions -type f \( -name action.yml -o -name action.yaml \) || exit
  fi
)"

while IFS= read -r file; do
  [[ -f "$file" ]] || continue
  if [[ "$file" == .github/actions/* ]]; then
    uses=$(yq -r '[(.runs.steps // [])[] | .uses | select(. != null)] | .[]' "$file")
  else
    uses=$(yq -r '[
      ((.jobs // [])[] | .uses | select(. != null)),
      ((.jobs // [])[] | (.steps // [])[] | .uses | select(. != null))
    ] | .[]' "$file")
  fi
  while IFS= read -r action; do
    action="${action%$'\r'}"
    [[ -z "$action" || "$action" == ./* || "$action" == docker://* || "$action" != *@* ]] && continue
    [[ "${action%@*}" == */.github/workflows/* ]] && continue
    files_for["$action"]+="$file"$'\n'
  done <<<"$uses"
  if [[ "$file" == .github/actions/* ]]; then
    using=$(yq -r '.runs.using // ""' "$file")
    if unsupported_runtime "$using"; then
      echo "::error file=$file::Action $file uses unsupported Node runtime $using"
      hit=1
    fi
  fi
done <<<"$files"

mapfile -t actions < <(printf '%s\n' "${!files_for[@]}" | sort)
for action in "${actions[@]}"; do
  [[ -z "$action" ]] && continue
  seen_in_scan=()
  reported_errors=()
  process_action "$action" "${files_for[$action]}" "$action" "" 0 0
done
exit "$hit"
