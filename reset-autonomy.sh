#!/usr/bin/env bash
set -euo pipefail

echo "Pushing recent updates"
git commit -a -m "updates"
git push

echo "Fetching repositories..."
git fetch origin
git fetch aiarachne

tmp=$(mktemp -d)

cleanup() {
    git worktree remove --force "$tmp/repo" 2>/dev/null || true
    rm -rf "$tmp"
}
trap cleanup EXIT

echo "Checking out Arachne's master..."
git worktree add --detach "$tmp/repo" aiarachne/master

echo "Merging upstream changes..."
git -C "$tmp/repo" merge --no-edit origin/master

echo "Pushing updated fork..."
git -C "$tmp/repo" push aiarachne HEAD:refs/heads/master

echo "Arachne's fork successfully synchronized."

rm -rf ../autonomy-state ../autonomy-home
