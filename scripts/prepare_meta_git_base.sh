#!/usr/bin/env bash
set -euo pipefail

owner=${ANIFIN_GITHUB_OWNER:-${GITHUB_REPOSITORY_OWNER:-zccrs}}
meta_repo=${ANIFIN_META_REPO:-${owner}/anifin-meta}
meta_owner=${meta_repo%%/*}
root_url="https://github.com/${meta_repo}.git"
sub=$(git -C builtin_meta rev-parse HEAD)

rm -rf meta_git
mkdir -p meta_git/years
git clone --filter=blob:none --bare --depth=1 "$root_url" meta_git/base.git
base=$(git --git-dir=meta_git/base.git rev-parse HEAD)
if [[ "$base" != "$sub" ]]; then
  git --git-dir=meta_git/base.git fetch --filter=blob:none --depth=1 origin "$sub"
  git --git-dir=meta_git/base.git update-ref HEAD "$sub"
fi
printf '%s\n' "$sub" > meta_git/BASE_COMMIT

while read -r mode type sha path; do
  [[ "$mode" == 160000 && "$path" == meta/* ]] || continue
  year=${path#meta/}
  [[ "$year" != */* && -n "$year" ]] || continue
  if [[ "$year" == common ]]; then
    repo_name=anifin-meta-common
  else
    repo_name="anifin-meta-${year}"
  fi
  repo="meta_git/years/${year}.git"
  git init --bare "$repo" >/dev/null
  git --git-dir="$repo" remote add origin "https://github.com/${meta_owner}/${repo_name}.git"
  git --git-dir="$repo" fetch --filter=blob:none --depth=1 origin "$sha"
  git --git-dir="$repo" update-ref refs/heads/base "$sha"
  git --git-dir="$repo" symbolic-ref HEAD refs/heads/base
done < <(git --git-dir=meta_git/base.git ls-tree -r "$sub" meta/)

du -sh meta_git/base.git meta_git/years
cat meta_git/BASE_COMMIT
