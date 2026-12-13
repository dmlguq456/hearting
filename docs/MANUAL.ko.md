# 하팅 사용 설명서

처음 하팅을 쓰는 사람이 순서대로 읽고 따라 할 수 있게 쓴 글이다. 명령을
외울 필요는 없다 — 원하는 결과를 평소 말로 설명하면 된다(3장).

## 0. 먼저 읽기: 이 글과 정본 문서

이 글은 **순서와 위치를 안내**한다. 규칙과 계약의 정본은 기존 문서
(`core/`, `README.ko.md`, `docs/INSTALL_LAYOUT.md`)와 코드에 있고, 이 글은 그것을
복사하지 않는다. 세부 모양은 각 장의 링크가 가리키는 정본을 따른다.

이 글에서 다룬 명령은 2026-12-14에 이 기계에서 읽기 전용으로 돌려 보고
출력을 맞춘 것이다. 설치·업데이트·삭제 명령은 돌리지 않고 정본 문구를
그대로 인용했다. 출력에 나오는 날짜와 판 번호는 그날의 값이다.

## 1. 설치하기

필요한 것은 Python 3.10 이상, `curl` 또는 `wget`, 그리고 쓰려는 런타임의
프로그램이다. 설치는 한 줄이다:

```bash
curl -fsSL https://github.com/dmlguq456/hearting/releases/latest/download/install.sh | sh
```

```bash
python3 --version   # 3.10 이상인지 먼저 확인
```

설치하면 `~/.local/bin`에 `hearting`과 `harness`(같은 프로그램의 두 이름),
`fleet`이 놓이고, 세 런타임에 패키지 한 벌이 활성화된다. 이 폴더가 `PATH`에
없으면 아래 명령을 찾지 못하니, 셸을 새로 열거나 `PATH`에 더한 뒤 다시
시도한다(부록 A).

설치는 로그인 자격증명, 진행 중인 세션, 로그, 데이터베이스를 건드리지
않는다. 내려받은 파일은 같은 판의 SHA-256 체크섬으로 확인한 뒤에
설치되며, 체크섬이 맞지 않으면 설치가 멈춘다. Codex가 있으면 같은 거래
안에서 Codex 실행을 감싸는 입구도 설치되며, 업데이트는 그것을 복구하고
`hearting uninstall codex`는 설치 전의 명령 연결을 정확히 되돌린다
(`README.ko.md` 빠른 시작).

자동 업데이트 확인을 쓰지 않으려면 설치할 때 `--no-auto-update`를 붙인다:

```bash
curl -fsSL https://github.com/dmlguq456/hearting/releases/download/v2.0.0/install.sh | sh -s -- --no-auto-update
```

## 2. 설치가 됐는지 확인하기

설치는 끝났어도 이미 열려 있는 세션은 새 버전을 저절로 읽지 않는다.
파일이 바뀌는 것과 세션이 새 지침을 읽는 것은 다른 일이다. 그래서 설치
뒤에는 꼭 한 번 지금 무엇이 살아 있는지 확인한다:

```bash
hearting runtime status --runtime all
```

```text
claude: status freshness=fresh next=none
codex: status freshness=fresh next=none
opencode: observed v2
opencode: status freshness=fresh next=none
```

세 런타임이 모두 보이면 설치된 것이다. `freshness=fresh`는 최신 판이고,
`next=none`은 더 할 조치가 없다는 뜻이다. `next`에 재호출·새 세션·재시작이
적혀 보이면 그 지시대로 이미 열린 세션을 새로 열어야 새 판이 그 세션에
적용된다(`docs/INSTALL_LAYOUT.md`).

깊이 검사하려면 엄격(doctor) 검사를 쓴다:

```bash
hearting runtime doctor --runtime all --strict
```

```text
claude: doctor freshness=fresh next=none
codex: doctor freshness=fresh next=none
opencode: doctor freshness=fresh next=none
surface claude: present label=release:v4.111.0:… root=~/.claude/.harness/bundles/…/source
surface codex: present label=release:v4.111.0:… root=~/.codex/.harness/bundles/…/source
surface opencode: present label=release:v4.111.0:… root=~/.config/opencode/.harness/bundles/…/source
surface release: present label=v4.111.0 root=~/.local/share/hearting/current
surface-skew: none compared=claude,codex,opencode,release
```

`surface-skew: none`은 세 런타임과 배포 판이 서로 어긋나지 않았다는
뜻이다. `label`의 판 번호는 기계마다 다르므로 예시로만 본다. 어느 한 줄이
라도 문제를 적어 보이면 그 줄을 그대로 복사해 두고, 다시 설치(refresh)
하기 전에 원인을 먼저 읽는다.

자동 업데이트가 도는지 본다:

```bash
hearting auto-update status
```

```text
auto-update status: configured (systemd-user)
managed release: version=v4.111.0 channel=pinned
scheduler health: ok (systemd user timer inspected)
scheduler state: loaded=yes active=yes enabled=yes
last trigger: Mon 2026-12-14 00:15:23 KST
last result: success (exit=0)
```

`channel=pinned`는 판을 고정해 두었다는 뜻이고, `last result: success`는
마지막 자동 확인이 성공했다는 뜻이다.

내가 직접 고칠 수 있는 설정 파일은 한 명령으로 본다:

```bash
harness config status
```

전부 `ok`여야 한다(예시):

```text
✓ session-shell        ok   ~/.config/hearting/session-shell.json
✓ fleet                ok   ~/.config/hearting/fleet.json
✓ compute-hosts        ok   ~/.config/hearting/compute-hosts.yaml
✓ dispatch-defaults    ok   ~/.config/hearting/dispatch-defaults.yaml
✓ models-conf.claude   ok   ~/.claude/agent-config/models.conf
```

여기에 적힌 파일은 하팅이 읽지만 소유하지 않는, 사용자가 직접 고치는
파일이다. 설치와 업데이트는 이 파일들을 덮어쓰지 않는다
(`docs/INSTALL_LAYOUT.md`).

업데이트는 `hearting update`로 한다. 새 판은 먼저 따로 받아 검사한 뒤에
바꾸므로 실패하면 이전 판으로 되돌아간다. 업데이트 뒤에는 다시
`hearting runtime status --runtime all`을 돌려, 열린 세션이 새 세션으로
열려야 하는지 확인한다.

## 3. 첫 세션 시작하기

1. **상태를 먼저 확인한다.** 2장의 `hearting runtime status --runtime all`에서
   `next`에 조치가 남아 있으면 먼저 그 지시를 따른다. 세션에 새 지침이
   실리는 시점은 설치가 아니라 세션을 여는 때이기 때문이다.
2. **런타임은 평소대로 켠다.** 하팅이 실행을 대신하지 않는다. Claude·Codex·
   OpenCode를 여는 법은 종전과 같다.
3. **이전 맥락은 자동으로 따라온다.** 새 세션은 이 프로젝트의 기존 결정과
   기록을 기억에서 찾아 읽는다. 더 찾고 싶으면 "이전 결정을 찾아서
   …에 적용해줘"처럼 말하면 된다. 기록 한 건을 근거로 쓸 때는 요약만으로
   판단하지 않고 원문을 읽는다(`core/WORKFLOW.md` §0.1).
4. **이해만 원하는 말**("이 프로젝트가 어떻게 돼 있어?", "지금 상태 알려줘")
   은 기록을 새로 쓰지 않고 읽기만 한다. 무언가 만들거나 고치길 원하면
   그 결과를 말로 설명한다:

   > "이 저장소를 분석하고 다음 기능을 위한 PRD를 만들어줘."
   > "로그인 API를 구현하고 테스트한 뒤 변경 보고서까지 남겨줘."

5. **답을 기다리는 질문은 이 명령으로 본다**(읽기 전용):

   ```bash
   hearting run questions
   ```

   첫 줄이 지금 몇 건이 현재이고 몇 건이 오래됐는지 알려주고, 질문마다
   선택지와 답하는 법이 붙는다. 답장 자체는 6장에 있다.

## 4. 일 맡기기

*(작성 중 — 이 장은 확정되면 다시 쓴다. 지금 정본은
`core/WORKFLOW.md` §0.2–0.3과 `capabilities/README.md`이다.)*

## 5. 창과 패널 읽기

*(작성 중 — 지금 정본은 `README.ko.md`의 Fleet 절과
`docs/session-panel.md`(영어)이다.)*

## 6. 질문에 답하기

*(작성 중 — 답하는 원칙(진행/수정/중단)은 `core/WORKFLOW.md` §0.4에 있고,
카드 모양은 확정되면 다시 쓴다.)*

## 7. 결과 받기

일을 마치면 세션은 다섯 칸짜리 완료 보고를 남긴다. 부분 완료나 실패를
완료로 포장하지 않으며, 산출물 칸이 기록 위치를 알려준다:

```text
[완료 보고]
작업: <수행한 작업>
결과: <완료 | 부분 완료 | 실패 | 차단>
검증: <실행한 검증과 결과>
산출물: <확인할 경로 또는 없음>
남은 사항: <미완료 항목·위험·차단 요인 또는 없음>
```

읽는 법은 단순하다. `결과`가 부분 완료·실패·차단이면 `남은 사항`을 먼저
읽고, `검증` 칸에서 실제로 돌린 검사와 결과를 확인한다. 중간 단계의 성공
(시험 한 번의 통과 등)은 전체 완료가 아니다 — 모든 마지막 단계가 끝나고
열린 질문이 없을 때만 완료로 닫힌다(`core/WORKFLOW.md` §0.5–0.6).

산출물과 기록(계획·보고·시험 결과)은 프로젝트의 `.agent_reports/` 아래
작업 묶음 폴더에 쌓인다. 어느 폴더가 어느 작업인지는 완료 보고의 산출물
경로가 알려주고, 끝나지 않은 작업만 추리는 명령도 있다(저장소 안에서는
`python3 utilities/capability-route.py status --artifact-root .agent_reports --open-only`).
기록을 두는 기준과 보관 규칙은 `core/CONVENTIONS.md` §5가 정본이다.
작업이 끝났는데 기록이 열려 있으면 다음 세션이 그만큼 다시 찾아야
하므로, 세션은 끝낼 때 자기가 연 것을 닫는다.

## 8. 되돌리기

- **업데이트 실패**: `hearting update`는 새 판을 먼저 검사하고 실패하면
  이전 판으로 되돌아간다. 손으로 되돌릴 일은 없다.
- **검사 실패**: `harness verify`의 종료 코드가 무엇인지 본다(부록 A).
  `next`에 적힌 조치를 읽기 전에 다시 설치하지 않는다.
- **맡긴 일 취소·다시 열기**: 취소된 작업 기록은 그대로 남고, 같은 일을
  다시 시작하면 새 작업으로 이어서 맡길 수 있다. 자세한 절차는
  `core/WORKFLOW.md` §0.6이 정본이다.
- **설치 지우기**: `hearting uninstall [claude|codex|opencode|all]`을 쓴다.
  런타임 하나만 지우면 공용 링크는 남고, 전체를 지울 때만 하팅이 소유한
  공용 링크까지 제거된다. 사용자 설정 파일은 지워지지 않는다.

## 9. 여러 세션 감독하기

*(작성 중 — 지금 정본은 `core/OPERATIONS.md` §5.14이다.)*

## 부록 A. 자주 막히는 곳

- **`hearting`을 찾지 못함**: `~/.local/bin`이 `PATH`에 없다. 셸을 새로
  열거나 `PATH="$HOME/.local/bin:$PATH"`를 더한 뒤 다시 시도한다.
- **열린 세션이 새 판을 못 따라감**: 파일이 바뀌어도 열린 세션은 저절로
  다시 읽지 않는다. `hearting runtime status --runtime all`의 `next`가
  말하는 대로(재호출/새 세션/재시작) 세션을 새로 연다.
- **doctor에 문제가 적힘**: 그 줄을 그대로 복사해 원인을 먼저 읽는다.
  `next`가 재설치를 말할 때만 refresh한다. 같은 줄이 반복되면 그 줄이
  정본 문서(`docs/INSTALL_LAYOUT.md`)의 어느 규칙인지 대조한다.
- **`verify` 종료 코드**: `0` 전부 통과 · `1` 실행 실패 · `2` 검사 실패 ·
  `3` 차단됨(실행 중인 런타임이나, 덮으면 안 되는 실제 파일이 있음) ·
  `4` 어긋남 감지 · `64` 사용법 오류(`docs/INSTALL_LAYOUT.md`).
- **체크섬이 맞지 않음**: 내려받기 중 손상이다. 설치를 다시 시도한다.
  검증은 전송 손상을 잡고, 진위는 GitHub Release와 HTTPS가 앵커다.

## 부록 B. 내부 용어 풀어쓰기

| 문서의 말 | 사람 말 |
|---|---|
| runtime (런타임) | Claude·Codex·OpenCode 같은 실행 환경 |
| session (세션) | 대화 한 건 |
| route (작업 묶음) | 맡긴 일 한 건의 계획·진행·결과의 기록 |
| cycle (주기) | 산출물이 쌓이는 한 바퀴의 작업 공간 |
| artifact (산출물) | 결과물 파일(계획서·보고서·시험 결과 등) |
| capability (능력) | 코드·문서·실험 같은 작업 종류별 진행 길 |
| Fleet | 세 런타임의 세션과 작업자를 한눈에 보는 화면 |
| steward / supervisor (감독) | 다른 세션의 일을 맡아 챙기는 세션 |
| dispatch (분사) | 맡긴 일을 작업자에게 보내 시작시키는 것 |
| projection (투영본) | 설치본에 옮겨 적은 설정·지침 사본 |

## 부록 C. 문서 지도

| 문서 | 무엇이 있는지 |
|---|---|
| `docs/MANUAL.md` | 전체 흐름 지도 (영어, 이 글의 상위 문서) |
| `README.md` · `README.ko.md` | 설치·빠른 시작·개요 (한국어판) |
| `docs/INSTALL_LAYOUT.md` | 설치 계약, 검증 종료 코드, 지우기 규칙 |
| `core/WORKFLOW.md` | 일 맡기기·진행·보고·완료의 규칙 정본 |
| `core/CONVENTIONS.md` | 기록·산출물 보관 규칙 |
| `core/OPERATIONS.md` | git·감독·세션 간 통신 규칙 |
| `capabilities/` · `roles/` | 작업 종류와 역할의 정의 |
| `docs/` | 공개 페이지 |

---

*이 글은 아직 안정된 장만 다룬다. "작성 중"인 장(4·5·6·9)은 정본이 확정되면
다시 쓴다.*
