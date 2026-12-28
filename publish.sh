#!/usr/bin/env bash
# Hand the committed state to GitHub as one commit. The full history stays private.
set -euo pipefail
cd "$(dirname "$0")"
message=${1:?bash publish.sh "What changed"}
email=$(git config github.email) || { echo 'git config github.email fehlt'; exit 1; }
if git ls-remote --exit-code --heads github master >/dev/null; then
    git fetch -q github master
    parent=(-p github/master)
fi
commit=$(GIT_AUTHOR_EMAIL=$email GIT_COMMITTER_EMAIL=$email git commit-tree "HEAD^{tree}" ${parent[@]+"${parent[@]}"} -m "$message")
git push github "$commit:refs/heads/master"
