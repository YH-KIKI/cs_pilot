# 정책 출력 비교 기준선

`policy-output-v1-baseline.zip`은 2026-12-19 2차 개선 직전에 있던 미커밋 `app/agent` Python 파일과 검수 메타데이터 10개를 보존한다. origin/main은 이 구현을 포함하지 않아 같은 기준선이 아니다. API 키/환경 파일·실제 고객 정보·실행 DB·로그는 포함하지 않는다.

- SHA-256: `02d852052c84b662a261a41dc41fc607419db60d827433faa8e07328cb7fcc4f`
- 용도: `python -m scripts.compare_policy_outputs --output docs/new-comparison.json`의 오프라인 이전 코드 실행.
- 고정 제안/출처·기존 SQL·기준일을 공유하며 별도 프로세스에서 코드만 바꾼다. 유료 허용은 끈다. 원본 ZIP과 이전 평가 결과를 덮어쓰지 않는다.
- 복원은 `data/runtime/policy-baseline-해시/` 아래이며 ZIP 경로와 기존 파일 내용을 확인한다. 운영 코드나 배포 인덱스로 사용하지 않는다.

[전후 결과·한계](../p01-policy-output-v2-2026-12-19.md)
