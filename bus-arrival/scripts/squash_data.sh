#!/usr/bin/env bash
# data 브랜치의 이력을 최신 트리 하나로 줄인다. 파일 내용(트리)은 그대로다.
#
#   bash bus-arrival/scripts/squash_data.sh <data 브랜치를 체크아웃한 저장소>
#
# 수집 세션은 몇 분마다 data 브랜치에 커밋한다. 이력이 쌓이면 저장소가 커진다(옛 저장소는 8만 커밋, 약 470 MB).
# 최신 트리로 부모 없는 커밋 하나를 만들어 강제 푸시한다. 그 사이 누가 data에 푸시했으면
# --force-with-lease가 거절하므로 새 데이터를 지우지 않는다(그때는 실패로 끝나고 다음 주에 다시 한다).
#
# 환경 변수: DATA_BRANCH(기본 data), DATA_REMOTE(기본 origin).
# 체크아웃은 부모 하나까지 있어야 한다(fetch-depth: 2). 부모가 없으면 이미 한 커밋이라 아무것도 하지 않는다.
set -euo pipefail

repo=${1:-.}
branch=${DATA_BRANCH:-data}
remote=${DATA_REMOTE:-origin}

tip=$(git -C "$repo" rev-parse HEAD)
if ! git -C "$repo" rev-parse -q --verify 'HEAD^' >/dev/null; then
  echo "::notice::$branch already has a single commit; nothing to squash"
  exit 0
fi

tree=$(git -C "$repo" rev-parse 'HEAD^{tree}')
stamp=$(date -u +%Y-%m-%dT%H:%MZ)
new=$(git -C "$repo" commit-tree "$tree" -m "data: squash history at $stamp (was ${tip:0:12})")
git -C "$repo" push -q --force-with-lease="refs/heads/$branch:$tip" "$remote" "$new:refs/heads/$branch"
echo "::notice::$branch squashed to one commit ${new:0:12} (tree unchanged)"
