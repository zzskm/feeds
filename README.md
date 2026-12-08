# feeds

3100 퇴근 버스 도착 데이터 수집 전용 공개 저장소입니다.

## 브랜치 구조

- **`main`**: 수집 스크립트(`bus-arrival/scripts/`), 워크플로(`.github/workflows/`), 테스트(`tests/`), 수집기 설계·분석 기록(`bus-arrival/reports/`, 2026-12-08에 `zzskm.github.io`에서 옮김). 봇은 이 브랜치에 커밋하지 않습니다.
- **`data`**: 수집 결과물만(`bus-arrival/*.json`, `bus-arrival/*.csv`, `.nojekyll`). 봇은 이 브랜치에만 커밋하며, GitHub Pages를 `data` 브랜치 루트(`/`)에서 배포합니다.
  - 배포 주소: `https://zzskm.github.io/feeds/bus-arrival/status.json` 등 (`zzskm.github.io`와 같은 출처)

## 초기 설정

1. GitHub Actions Secret `BUS_SERVICE_KEY` 등록
2. **Settings → Pages → Build and deployment**: Source = `Deploy from a branch`, Branch = `data` / `/ (root)`
3. 이력이 커지면 `data` 브랜치만 orphan 커밋으로 새로 시작해도 `main`과 `zzskm.github.io`에 영향이 없습니다.

## 워크플로

| 워크플로 | 언제 | 하는 일 |
|---|---|---|
| `bus_arrival.yml` | 평일 스케줄 3개, 외부 cron(cron-job.org, 평일 15:55·18:55 KST `workflow_dispatch`), 수동 | 16:00~22:00 수집 세션. 몇 분마다 `data`에 커밋한다. |
| `bus_data_squash.yml` | 일요일 03:17 KST, 수동 | `data` 이력을 최신 트리 커밋 하나로 줄인다(`bus-arrival/scripts/squash_data.sh`). 내용과 주소는 그대로다. 수집과 같은 concurrency 그룹이라 세션 중에는 기다린다. 그 사이 `data`가 바뀌었으면 `--force-with-lease`가 거절해 아무것도 지우지 않는다. |
| `bus_source_probe.yml` | `bus-probe/**` 푸시, 수동 | 러너 3대에서 도착 정보 출처를 확인한다. |
| `bus_tests.yml` | 코드·테스트·워크플로 변경 | 단위 테스트와 `session.sh` 문법 검사. |

외부 cron은 저장소 `zzskm/feeds`만 고른 fine-grained 토큰(Actions: Read and write)을 쓴다. 토큰 값은 cron-job.org에만 있다.
