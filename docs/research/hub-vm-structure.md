# Hub VM 내부 구조와 기본 OS 비교 (2026-12-22)

Palimpsest Hub로 레이어를 빌드해 띄운 VM 1대와, 같은 기본 이미지로 Nova에서 바로 띄운 VM 2대에 SSH로 접속해 비교했다.
일반 VM을 2대 둔 이유는 VM마다 원래 달라지는 부분(호스트 키, machine-id, 로그)을 가려내기 위해서다.

## 조건

| 항목 | 값 |
|---|---|
| 기본 이미지 | `ubuntu:24.04-server-pbr-hotplug-26-07-29` (세 VM 동일) |
| 사양 | `cpu.1c_2g`, 부팅 볼륨 20 GiB, 같은 네트워크·키페어·보안 그룹 |
| Hub 레이어 | `alpine:3.20` + 파일 1개 + 명령 1개(`layer-tool`), HTTP 8080 상주 앱, readiness 검사 있음 |
| 실행 방식 | Hub `oci-chroot` (현재 표준 방식) |
| 접속 | `ubuntu` 계정 SSH. 호스트 키는 콘솔 출력으로 확인 |

## 같은 점

- OS 릴리스, 커널과 부팅 인자, PID 1(systemd), 루트 파일시스템과 마운트 목록, dpkg 패키지, snap, 계정이 같다.
- 루트 파일시스템 약 88,000개 경로의 권한·소유자·크기·SHA-256을 비교했다(200 MiB 이상 파일은 크기까지만).
  `/usr`, `/bin`, `/lib`, `/boot`, `/opt`, `/home`, `/root`에는 차이가 없다.
- SSH 세션의 마운트 네임스페이스는 PID 1과 같다. 즉 SSH는 기본 OS로 들어간다.

## 다른 점

| 항목 | Hub VM에만 있는 것 |
|---|---|
| 파일 | `/var/lib/palimpsest-instance/`(레이어, `runner.py`, `spec.json`, `writable.ext4`)와 systemd 유닛 |
| 서비스 | `palimpsest-instance.service` |
| 장치·모듈 | loop 장치 4개(레이어 3, 쓰기 공간 1), `overlay` 커널 모듈 |
| 프로세스·포트 | `runner.py`, 앱, 앱이 연 8080 포트 |
| 디스크 | 쓰기 공간으로 8 GiB 파일을 예약(명목 크기. 측정 시점 실제 블록 사용은 약 72 MB) |

## SSH 화면과 앱 화면

| | SSH 접속자 | 레이어 앱 |
|---|---|---|
| `/` | Ubuntu 24.04 | Alpine 3.20 |
| `layer-tool` | 없음 | 있음 |
| `/var/lib/palimpsest-instance/merged` | 빈 폴더 | 앱의 `/` |
| 서로 쓴 파일 | 앱이 쓴 `/srv` 파일이 안 보임 | SSH로 쓴 `/srv` 파일이 안 보임 |
| 네트워크·PID 네임스페이스, 커널, 호스트 이름 | 공유 | 공유 |

앱 프로세스는 SSH의 `ps`에 보이고 포트에도 접속된다. 관리자는 `nsenter`와 `chroot`로 앱 화면에 들어갈 수 있다.

## 준비 프로그램(`runner.py`)의 부담

측정 시점은 앱 준비 완료 뒤 유휴 상태, 60초다.

| 항목 | 값 |
|---|---|
| 메모리 | PSS 15.4 MiB, RSS 24.9 MiB |
| 서비스 전체 메모리(앱과 파일 캐시 포함) | 23.8 MiB, 최대 25.0 MiB |
| CPU | 60초 동안 0.03초(약 0.05%) |

앱이 출력을 많이 내거나 자주 재시작하는 경우는 재지 않았다.

## 한계

- VM 1대, CPU 전용, 작은 Alpine 레이어 1종의 결과다. GPU·클러스터 프로필은 준비 코드가 달라 별도 확인이 필요하다.
- 세 VM의 가동 시간이 달라 전체 메모리 사용량은 비교하지 않았다.
- `lifecycle=dev`는 세션 보고 서비스가 하나 더 붙는다. 이번에는 `service`로 측정했다.

## 소스

[`scripts/benchmarks/supplement/hub_vm_structure/`](../../scripts/benchmarks/supplement/hub_vm_structure/): `run.py`(생성·접속·정리), `collect.py`(게스트 수집), `analyze.py`(비교).
원본 JSON은 내부 주소가 들어 있어 레포에 넣지 않는다. VM, 볼륨, 유동 IP, 보안 그룹, 키페어, 이미지 작업은 삭제 후 0개로 조회됐다.
