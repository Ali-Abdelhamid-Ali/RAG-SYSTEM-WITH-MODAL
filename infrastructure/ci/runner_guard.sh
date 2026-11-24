#!/usr/bin/env bash
# Pre-job hook of the self-hosted runner (ACTIONS_RUNNER_HOOK_JOB_STARTED).
#
# The runner sits on the production host, so the rules live HERE, root-owned
# on the server, where a commit cannot change them:
#   * only this repository;
#   * the pusher and the triggering account are on the allowlist
#     (/opt/rag-assistant/ci/allowed-actors, one GitHub login per line);
#   * only push, workflow_dispatch and workflow_call (from those) start a job;
#     pull_request from a fork never does;
#   * the deploy workflow runs only on refs/heads/main.
# A non-zero exit fails the job before any of its steps runs.
set -euo pipefail

REPOSITORY=${RAG_CI_REPOSITORY:-bdcbiz/RAG-SYSTEM-MVP-UNI}
ALLOWLIST=${RAG_CI_ALLOWLIST:-/opt/rag-assistant/ci/allowed-actors}
DEPLOY_WORKFLOW=.github/workflows/deploy.yml

refuse() { echo "runner_guard: refused: $*" >&2; exit 1; }

[ "${GITHUB_REPOSITORY:-}" = "$REPOSITORY" ] || refuse "repository ${GITHUB_REPOSITORY:-<unset>}"
[ -r "$ALLOWLIST" ] || refuse "no allowlist at $ALLOWLIST"

allowed() {
  local who=$1
  [ -n "$who" ] && grep -vE '^\s*(#|$)' "$ALLOWLIST" | tr -d ' \t\r' | grep -qxF "$who"
}
allowed "${GITHUB_ACTOR:-}" || refuse "actor ${GITHUB_ACTOR:-<unset>} is not on the allowlist"
allowed "${GITHUB_TRIGGERING_ACTOR:-${GITHUB_ACTOR:-}}" || refuse "triggering actor is not on the allowlist"

case "${GITHUB_EVENT_NAME:-}" in
  push|workflow_dispatch|pull_request) ;;
  *) refuse "event ${GITHUB_EVENT_NAME:-<unset>}" ;;
esac
if [ "${GITHUB_EVENT_NAME}" = "pull_request" ] && [ -n "${GITHUB_HEAD_REPOSITORY:-}" ] \
   && [ "${GITHUB_HEAD_REPOSITORY}" != "$REPOSITORY" ]; then
  refuse "pull request from a fork"
fi

# GITHUB_WORKFLOW_REF = <owner>/<repo>/<path>@<ref> of the top-level workflow.
workflow_ref=${GITHUB_WORKFLOW_REF:-}
case "$workflow_ref" in
  "$REPOSITORY/$DEPLOY_WORKFLOW@"*)
    [ "$workflow_ref" = "$REPOSITORY/$DEPLOY_WORKFLOW@refs/heads/main" ] || refuse "deploy outside main ($workflow_ref)"
    [ "${GITHUB_REF:-}" = "refs/heads/main" ] || refuse "deploy on ${GITHUB_REF:-<unset>}"
    ;;
  "$REPOSITORY/.github/workflows/"*) ;;
  *) refuse "workflow ${workflow_ref:-<unset>}" ;;
esac
echo "runner_guard: accepted ${GITHUB_EVENT_NAME} by ${GITHUB_ACTOR} on ${GITHUB_REF:-?} (${workflow_ref##*/})"
