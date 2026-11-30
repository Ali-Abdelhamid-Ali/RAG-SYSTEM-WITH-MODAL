#!/bin/bash
# Build the release of refs/heads/next with that commit's own build_release.sh.
set -e
cd /opt/rag-assistant/incoming/src/repo
C=$(git rev-parse next)
git checkout -q --detach "$C"
echo "$C"
RAG_BUILD_NETWORK=host setsid nohup bash tools/production/build_release.sh "$C" --repo /opt/rag-assistant/incoming/src/repo --out /opt/rag-assistant/incoming --platform linux/amd64 > /opt/rag-assistant/incoming/build-${C:0:7}.log 2>&1 < /dev/null &
sleep 3
pgrep -f "tools/production/build_release.sh $C" >/dev/null && echo STARTED
