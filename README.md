# feeds

3100 퇴근 버스 도착 데이터 수집 전용 공개 저장소입니다.

## 브랜치 구조

- **`main`**: 수집 스크립트(`bus-arrival/scripts/`), 워크플로(`.github/workflows/`), 테스트(`tests/`). 봇은 이 브랜치에 커밋하지 않습니다.
- **`data`**: 수집 결과물만(`bus-arrival/*.json`, `bus-arrival/*.csv`, `.nojekyll`). 봇은 이 브랜치에만 커밋하며, GitHub Pages를 `data` 브랜치 루트(`/`)에서 배포합니다.
  - 배포 주소: `https://zzskm.github.io/feeds/bus-arrival/status.json` 등 (`zzskm.github.io`와 같은 출처)

## 초기 설정

1. GitHub Actions Secret `BUS_SERVICE_KEY` 등록
2. **Settings → Pages → Build and deployment**: Source = `Deploy from a branch`, Branch = `data` / `/ (root)`
3. 이력이 커지면 `data` 브랜치만 orphan 커밋으로 새로 시작해도 `main`과 `zzskm.github.io`에 영향이 없습니다.
