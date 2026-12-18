#!/usr/bin/env bash
# runner-not-acquired.sh — did any job of a workflow run fail because GitHub never gave it a runner?
#
#   .github/scripts/runner-not-acquired.sh <run-id>     # exit 0: yes, and the jobs are listed; exit 1: no
#
# A hosted runner that is short of capacity (macOS arm64 is the usual one) leaves the job
# cancelled with the annotation "The job was not acquired by Runner of type hosted even after
# multiple attempts". Nothing in the repository failed, so nightly.yml does not report such a run
# on its first attempt and nightly-retry.yml re-runs its failed jobs once.
#
# Needs: gh, GH_TOKEN with actions:read and checks:read, GITHUB_REPOSITORY (or GH_REPO).
set -euo pipefail

run_id="${1:?usage: runner-not-acquired.sh <run-id>}"
repo="${GH_REPO:-${GITHUB_REPOSITORY:?GITHUB_REPOSITORY or GH_REPO must be set}}"

found=1
while read -r job_id job_name; do
  [ -n "$job_id" ] || continue
  if gh api "repos/$repo/check-runs/$job_id/annotations" --jq '.[].message' \
      | grep -q 'not acquired by Runner'; then
    echo "no runner for: $job_name"
    found=0
  fi
done < <(gh api --paginate "repos/$repo/actions/runs/$run_id/jobs" \
           --jq '.jobs[] | select(.conclusion == "cancelled" or .conclusion == "failure") | "\(.id) \(.name)"')
exit "$found"
