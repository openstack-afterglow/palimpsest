# OCI-root 첫 OpenStack 시험 (run ocr-6352cf92, 2026-12-23)

상태: 시험 완료 (A 단계·C 단계 pass). 기능은 PR에서도 기본 꺼짐(`PALIMPSEST_HUB_INSTANCE_OCI_ROOT_CARRIERS` 비움).
운영 Hub와 운영 배포는 건드리지 않았다. 시험은 전용 시험용 Hub에서 실제 Nova/KVM 위에서 수행했다.

## 범위와 환경

- 브랜치 `feat/oci-root-instances`, 시험 시점 HEAD `47cade5` (63167fd 포함). 시험 실행 파일은 `47cade5` 커밋 이후 기록 도구다.
- 시험용 Hub: 이 Mac의 컨테이너(API, Redis), 릴레이 VM(포트 전달만), 빌드 워커 VM(root amd64 BuildKit).
- 캐리어 고정: 이미지 해시로 고정된 캐리어 1개. 같은 Hub에서 oci-chroot(기준선)와 oci-root를 함께 실행.
- 소유자 승인(2026-12-23): OCI-root VM, 비공개 Glance 업로드 1건, 시험용 Hub, 이 실행이 만든 자원 정리.

## 결과

| 검사 | 결과 | 핵심 수치 |
|---|---|---|
| A1 부팅 | pass | 콘솔 로그 `logs/a-root2-console-a1.log` (수치는 검사 파일 참조) |
| A2 SSH·워크로드 | pass | 첫 시도는 검사 결함(응답 렌더링 순서)으로 실패, 두 요청으로 반복해 pass |
| A3 | pass | 검사 파일 `checks/A3-a-root2.json` (항목 세부는 원문 참조) |
| A5 Hub 재시작 중 워크로드 | pass | Hub 재시작 후 상태 `running`, Hub `ready` |
| A6 부트스트랩 만료 | pass | 생성 후 2594 s(만료 전)와 3787 s·4010 s(만료 후, guest uptime 3770 s·3970 s)에도 ACTIVE, SSH 정상 |
| A4 soft 재부팅 | pass | 새 부팅에서 SSH 복귀 31.3 s, 상위 레이어 토큰과 이전 시작 기록 유지 |
| A4 hard 재부팅 | pass | SSH 복귀 31.2 s, 같은 root overlay, host key 불변 |
| A4 정지/시작 | pass | 정지 3.7 s, 정지 중 SSH 거부(exit 255), 시작 후 SSH 102.9 s |
| A7 oci-root vs oci-chroot | pass | 같은 이미지에서 두 모드 동작, 차이는 root 구성 |
| A8 삭제 | pass | Hub 삭제 17.7 s, Nova 서버·볼륨·포트 부재 확인 기록 |
| B oci-chroot 기준선 | pass | 기준선 VM 생성·삭제(B-delete) 23.9 s |
| H 입장 거부 | pass | 캐리어 아닌 이미지, 작은 부팅 볼륨 거부(422) |
| carrier-digest | pass | 디스크 sha256 일치, 케이스 22개 동일 |
| C-ubuntu | pass | 빌드 44.7 s(3 레이어), 기동 52.8 s, apt 설치 인터넷 경유 성공 |
| C-python | pass | 빌드 29.3 s(6 레이어), 기동 78.5 s, python 3.12, SQLite 질의 |
| C-postgres | pass | 빌드 145.1 s(14 레이어), 기동 201.7 s, PostgreSQL 16, SQL 결과 정확 |
| C-nginx | pass | 빌드 43.2 s(9 레이어), 기동 104.8 s, HTTP 200, 내용 일치 |
| C-torch | pass | 빌드 122.2 s(8 레이어), 기동 100.5 s, torch 2.5.1+cpu, 정확 정수 행렬곱, Freivalds 상대오차 1.1e-15 |

## 시험 중 실패와 원인 (기록 그대로)

1. **A2 첫 시도 실패 — 검사 결함.** 테스트 서비스가 쓰기 뒤 첫 요청에 이전(빈) 값을 돌려줬다. 게스트 결함이 아님을 확인하고 두 요청으로 반복해 통과.
2. **C-torch 첫 시도 실패 — 시험용 Hub 쿼터.** 이미지 이름 5개 쿼터에 막혀 빌드가 시작되지 않았다. 기존 이름의 새 버전으로 재빌드해 해결(제품 결함 아님, 시험 환경 제약).
3. **C-torch 둘째 시도 실패 — 검사 스크립트 결함.** tar 루프 변수가 이미지 이름을 덮어썼다. 수정 후 재빌드, 셋째 실행에서 pass.
4. **Keystone·Neutron·Glance·Nova 시간 초과 다수.** 재시도 후 통과한 것과 후속 조회가 실패한 것이 있다. 재시도 로직이 흡수한 경우는 pass로 기록, 조회가 끝까지 실패한 경우는 "확인 못 함"으로 둔다.

## 시험 범위에서 빠진 것 (정직하게)

- Keystone 읽기 전용 서비스 계정은 만들지 않았다(관리 권한 없음). 시험용 Hub는 호출자 토큰을 자기 자신으로 검증하고 한 프로젝트 한 사용자만 허용한다. 따라서 역할 추론·그룹·system-scope 조회는 시험되지 않았다.
- 동시 배포(최대 20대)와 GPU 시험은 하지 않았다. b4-small 실험이 끝난 뒤에만 한다.
- 운영 Hub, 운영 배포, 운영 oci-chroot 경로는 건드리지 않았다.

## 자원 정리 상태

- 이 실행의 시험 VM(A·B·C 케이스)은 모두 Hub에서 deleted, 해당 검사 파일에 부재 확인 기록이 있다. 2026-12-23 19:50 KST 이후의 서버·볼륨·유동 IP·포트 목록 조회는 모두 성공했고, 시험 VM과 그 부트 볼륨·유동 IP는 목록에 없었다.
- 시험용 Hub 기반 자원은 동시 배포·GPU 시험에 다시 쓰므로 남긴다: 릴레이 VM, 빌드 워커 VM과 scratch 볼륨, 캐리어 이미지, 키페어, 보안 그룹, 플로팅 IP, Hub 컨테이너.

## 병합 전 단위 테스트 (커밋 `47cade5`, macOS)

- 포터블 레인: 첫 실행에서 129건 실패. `ansible-playbook`을 PATH에 넣고 그 129건만 다시 돌려 127건 통과. 남은 2건은 저장소 폴더 안에 임시 디렉터리를 만들고 상위 경로 권한을 검사하는 테스트로, 저장소 사본이 `/tmp` 아래에 있어 실패했다. 홈 폴더 아래 사본에서는 2건 모두 통과.
- Hub 레인: 2건 실패(`test_session_observer`). 실행 환경이 `/bin/ps` 실행을 막아 생긴 실패이며, 막히지 않은 환경에서의 통과는 아직 확인하지 않았다.
- `47cade5` 뒤의 커밋은 이 결과에 포함되지 않는다.

## 근거 파일

시험 원장과 검사 원문은 시험 폴더(`checks/*.json`, `ledger.jsonl`, `events.jsonl`, `logs/finish.log`)에 있다. 자격증명과 내부 주소는 이 문서에 넣지 않았다.
