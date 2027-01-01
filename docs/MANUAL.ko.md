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

필요한 것은 Python 3.11 이상, `curl` 또는 `wget`, 그리고 쓰려는 런타임의
프로그램이다. 설치는 한 줄이다:

```bash
curl -fsSL https://github.com/dmlguq456/hearting/releases/latest/download/install.sh | sh
```

```bash
python3 --version   # 3.11 이상인지 먼저 확인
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

맡기는 방법은 말로 설명하는 것뿐이다(3장). 뒤의 선택과 기록은 세션이 한다 —
아래 명령은 세션이 속으로 여는 모양을 보여 주는 것이지, 직접 칠 필요는 없다.

1. **작은 일은 지금 세션이 바로 한다.** 되돌릴 수 있는 작은 수정과 그 검사까지
   한 묶음이면 세션이 읽고, 고치고, 검사한 뒤 보고한다. 시작을 따로 선언하지
   않아도 작업 기록이 자동으로 남는다.
2. **큰 일은 작업 묶음(route)으로 맡긴다.** 여러 모듈을 건드리거나 오래
   걸리거나 방향을 먼저 정해야 하는 일은 세션이 묶음으로 연다. 시작하면
   `[경로]` 한 줄이 분야·종류·묶음 번호를 알려준다.
3. **방향이 분명하면 바로 열고, 애매하면 틀부터 잡는다.** 모양을 생략하면 첫
   단계인 frame(틀 잡기)이 일의 종류와 단계 구성을 제안한다:

```bash
hearting run capability-route compose --start --prompt-file <과제 파일>
hearting run capability-route compose --start --shape solo --capability autopilot-code --prompt-file <과제 파일>
```

방향이 분명하면 `solo`(한 세션이 끝까지)나 `team`(단계별 작업자)으로 바로
연다. 분야(field)는 일의 종류 이름이다 — 코드·문서·실험·조사·계획·설계처럼
세션이 보고 고른다.

4. **원하는 것을 다섯 가지로 말해 두면 그대로 실린다.** 무엇을 만들지(의도),
   왜 필요한지(왜), 어디까지 할지(범위), 하지 말 것, 끝났다고 볼 기준(완료)을
   함께 말하면, 시작 전 의도 카드에 그 내용이 그대로 적힌다. 카드를 읽고
   답하는 법은 6장에 있다.
5. **검토 강도는 이름으로 보인다.** `quick`은 만든 이의 자기 검사까지,
   `standard`는 여기에 독립 검토 하나가 붙고, 그 위로는 검토가 겹겹이 붙으며
   독립 시험까지 붙는다. 위험이 큰 일일수록 강해지고, 강도는 카드의 `경로`
   줄에 적힌다.

일의 종류를 고르는 규칙은 `core/WORKFLOW.md` §0.2가 정본이고, 모양과
강도의 표는 §0.2.1과 `core/CONVENTIONS.md` §1, 종류별 카탈로그는
`capabilities/README.md`가 정본이다.

## 5. 창과 패널 읽기

볼 곳은 두 군데다. 세션 옆에 붙는 **패널**은 그 세션 하나를, 터미널에서
`fleet`으로 여는 **Fleet**은 기계에 떠 있는 모든 세션을 보여 준다. 아래
예시는 v4.116.0 화면을 바탕으로 줄여 본 모양이다(너비에 따라 줄고 접힌다).

### 옆 패널 읽기

세션을 열면 오른쪽에 약 40칸 너비의 패널이 붙는다. 위에서 차례로 본다:

- **머리 줄**: 상태 기호와 세션 번호, 런타임 이름. 감독 세션에는 `⚑`가
  붙는다. 기호는 `⠏` 일하는 중, `●` 쉬는 중, `◑` 답 대기 중이다. 답을
  기다릴 때는 패널 테두리 전체가 붉게 숨 쉰다.
- **REPO**: 저장소 이름, 괄호 안의 가지와 위쪽/아래쪽 차이(`↑2`는 원격보다
  두 칸 앞), 그리고 이미 본판에 들어간 가지면 `💀merged` 표시. 아래
  `STATUS`·`BACKLOG`는 누르면 그 문서를 팝업으로 연다.
- **PEERS**: 감독 관계 한 줄 — 감독 세션 번호 `⚑` 뒤에 그 세션이 챙기는
  번호들이 온다. 관계가 없으면 이 줄은 없다.
- **MODEL**: 모델과 노력 단계, 오른쪽 끝의 문맥 게이지와 %. OpenCode는 그
  아래 비용도 보인다.
- **TITLE / NOW**: 세션 제목과 지금 하는 일. `NOW` 줄 끝의 `›`를 누르면 그
  세션의 이야기가 팝업으로 열린다.
- **작업 | 소통 | 기록 탭**: 작업에는 내가 맡겨 둔 일의 상자(route)가
  보인다. 안의 `direct`(내가 직접)·`dispatch`(내가 띄운 일)·`request`
  (주고받은 요청) 구역과, 예약 작업 줄(`◷` 예정, `✓` 실행됨, `✕` 실패)이
  여기 있다. 소통 탭에는 세션 간 토론 상자와 주고받은 요청·메시지가
  보인다. 끝나고 사라진 토론과 요청은 MESSAGES 팝업(`r`) 맨 아래 「지난 것」에서
  7일 동안 다시 읽는다. 기록 탭은 저장된 기억과 백로그를 보여 주며, 새 기억이
  저장되면 점이 붙는다.
- **RESOURCES**: 호스트별 CPU·GPU 사용량과 메모리, 어느 세션이 GPU를 잡고
  있는지(`[12]` 같은 번호). 처음엔 접혀 있고, `RESOURCES`를 누르면 펼친다.
  값은 최대 1분 간격으로 갱신되니 조금 늦을 수 있다.
- **USAGE**: 런타임별 사용량 창(5시간·7일·모델별)과 초기화까지 남은 시간
  (`↻` 뒤). 읽지 못한 값은 `?`로 보인다. 새로 가져오는 것이 아니라 Fleet가
  이미 모아 둔 기록을 보여 준다.

창이 좁아지면 패널은 아래쪽 한 줄 띠로 접힌다(`▾` 버튼, 다시 `▴`로 편다).
띠에는 상태·문맥·사용량·답 대기·ROUTE 건수처럼 꼭 봐야 할 값만 남고,
본문 영역이 너무 좁아지면 패널이 스스로 접힌다.

맨 아래 오른쪽의 `⚙`는 설정 팝업이다. 패널 배치와 테마, 모델과 노력 단계,
Fleet의 할당 방식 등을 여기서 바꾼다: `↑↓` 이동, `Tab` 그룹 이동, `/`로
검색, `Enter`로 열기, `←→`나 `-`/`+`로 값 조정, 다 고쳤으면 `s`로 저장한다
(`✓`는 저장됨, `*`는 아직 저장 안 됨). 설정 파일은
`~/.config/hearting/session-shell.json`이며, 패널 모습의 정본은
`docs/session-panel.md`, 켜고 끄는 법도 거기에 있다.

### Fleet 읽기

`fleet`을 열면 첫 화면이 OVERVIEW다. 맨 위 줄에는 호스트 이름, 상태별
집계(`⠏` 일하는 중, `●` 쉬는 중, `◑` 답 대기), 하팅 판 번호와 시각이
보이고, 그 아래 런타임별 사용량 요약이 붙는다(`u`를 누르면 더 보인다).
왼쪽에는 화면 목록(VIEWS: OVERVIEW · PEERS · ROUTES · QUESTIONS · HISTORY)과
프로젝트별 세션 나무가 있다. RESOURCES는 왼쪽 아래 상자를 눌러 열고,
MODELS · MEMORY · SYSTEM은 맨 아랫줄에 있다. `Tab`은 모든 화면을 차례로 돈다.

가운데 OVERVIEW 행은 한 세션씩 이렇게 읽는다:

```text
⠏ [aa] ⚑ claude 모델이름 xhigh  ━━━───── 30%  맡은 일 제목… (sample-app)  2h
● [12]     opencode 모델이름 max      ·    쉬는 중… (sample-app)            5h
┈ other-app/ ┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈  ◑답 대기 1 ┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈┈
```

기호·번호·감독 표시·런타임·모델·노력·문맥 게이지와 %·제목·나이 순이다.
프로젝트 구분 줄(`┈ 이름/ ┈`) 뒤에는 그 묶음의 열린 요청과 답 대기 건수가
붙는다. 행을 펼치면 마지막으로 입력한 말과 받은 메시지가 보인다.

감독받는 세션은 감독 바로 아래에 `└`로 들여 쓴다. 넓은 창에서는 나이 앞에
`LINK` 칸이 있어 열린 관계 중 가장 급한 하나를 적는다: `→ [b2] 요청 15m`은 [b2]의
답을 15분째 기다린다는 뜻이고, `←`는 내가 답할 요청, `⚑`는 감독하는 세션이다.
여럿이면 `+N`을 붙인다. 창이 좁으면 LINK부터 빠진다.

행 끝에 붙는 표시 두 가지가 있다. `옛판`은 아직 옛 판의 셸로 떠 있는
창이고, `번호`는 화면에 보이는 번호가 실제와 어긋난 자리다. 화면 위쪽
요약 줄에도 `옛 판 셸 n · 번호 어긋남 n`으로 셈이 보인다. 아래쪽에는
열린 route의 단계 줄(`2/4: execute`처럼 지금 몇 단계인지)과 최근 끝난
결과가 이어진다.

상태 기호를 한 번에 정리하면 이렇다: `⠏` 일하는 중, `●` 쉬는 중,
`◑` 답이 필요함, route 줄에서는 `✕` 실패·막힘, `✓` 끝남, `◌` 오래됨이나
모름. 자세한 화면 규칙과 키 조작은 `docs/session-panel.md`의 Fleet 절과
`README.ko.md`의 Fleet 절이 정본이다.

## 6. 질문에 답하기

세션이 시작 전 확인이 필요하거나 진행이 막히면 질문을 남긴다. 답은 대화에
뜬 카드에서 하거나, 아래 질문 게시판에서 골라 보낼 수 있다.

1. **기다리는 질문을 본다**(읽기 전용):

```bash
hearting run questions
```

```text
questions: 2 current · 2 older (2 ownerless) · observed now
S4:… message question · 10h · codex 01a26ff6
  <질문 본문>
      1) <선택지>  (recommended)
      2) <선택지>
  answer: hearting run questions answer <전체 id> --choice N | --text-file FILE
```

첫 줄은 지금 답을 기다리는 질문이 몇 건인지 알려준다. `(recommended)`가
붙은 선택지가 세션의 추천이다. 오래됐거나 주인이 끝난 질문은 id 줄만 보인다.

2. **번호로 답한다.** 번호는 게시판에 적힌 순서다:

```bash
hearting run questions answer <전체 id> --choice 1
```

여러 개를 골라도 되는 질문은 `--choice`를 반복한다. 긴 답이나 고칠 점을
적어야 할 때는 파일로 보낸다:

```bash
hearting run questions answer <전체 id> --text-file <답 파일>
```

3. **시작 전 의도 카드는 진행 / 수정 / 중단 중 하나를 고른다.** 고칠 게
   있으면 답 파일에 어느 부분을 어떻게 바꿀지 적는다 — `수정`을 고르면 그
   내용대로 카드가 다시 오고, `중단`이면 일은 시작되지 않는다. 카드의 `경로`
   줄은 읽어 두는 정보일 뿐, 답할 필요가 없다.
4. **답을 보내면 표시가 남는다.** 묻는 세션 쪽에 `✓ 답 보냄`이 남고 답은
   그 세션의 다음 대화로 전달된다. 답한 질문은 기다리는 목록에서 빠진다.

카드의 필드와 선택지 규칙은 `core/WORKFLOW.md` §0.4가 정본이다.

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

결과를 케언 화면에서도 보려면 앉아 있는 컴퓨터에서 `hearting connect cairn`을
한 번 친다. 이 컴퓨터의 `cairn` 명령을 찾고, 없으면 등록된 서버 가운데 자기
케언이 있는 곳을 쓴다(둘 이상이면 `--server <이름>`). 시험 자료를 케언이 받고
‘지금 볼 것’에 뜬 것까지 확인해야 「연결됨」이라고 하며, 그 전에는 「설정됨」과
모르는 것을 말한다. `hearting connect` 표에는 마지막 확인이 보인다. 끊을 때는
`hearting disconnect cairn`이다. 설정은 `cairn-register.json.off`로 남고, 케언의
자료와 케언 자체는 그대로다. 케언 없이도 하팅은 그대로 돈다.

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

창을 여러 개 띄워 두면 한 세션을 감독으로 정해 다른 창들을 챙기게 할 수
있다. 감독은 권한이 아니라 챙김 역할이다: 글을 전하고, 진행을 묻고, 결과를
받아 챙긴다. 감독 세션도 평소처럼 자기 일을 맡을 수 있다.

1. **감독 세션을 정한다.** 감독할 세션에서 역할을 켠다:

```bash
hearting run peer-steward steward on
```

이미 떠 있는 창을 챙기려면 그 창을 잇고, 새로 띄우면서 챙기려면 시작하면서
첫 글을 실어 보낸다(OpenCode는 프로젝트 경로가 첫 인자다):

```bash
hearting run peer-steward watch <이름|창>
hearting run peer-steward start <이름> --kind <종류> -- <첫 글>
```

`watch`는 그 창을 감독이 챙기는 목록에 올리고 바로 끝난다. 그 뒤로는 부탁한 일의
보고, 창이 닫히면 한 번 오는 알림, 두 시간마다의 감독 점검이 저절로 온다. 막 올린 창이
몇 초 안에 닫히면 다음 점검에서 보인다. 차례가 끝났다고
따로 깨우지는 않으므로, 끝나면 알고 싶은 일은 `request`로 부탁한다.

한 저장소의 감독은 최대 두 개까지다(설정으로 조절). 자리가 차면 알려 주며,
어느 한쪽에서 끄면 자리가 난다. 끄는 법은 감독 세션의 `steward off`,
대상 하나만 빼는 법은 `unwatch <대상>`이다.

2. **다른 창에 글을 보낸다.** 글은 받는 창의 화면에 사람이 읽는 글로
   들어간다. 그래서 몇 줄로 짧게 쓰고, 자세한 내용은 파일에 넣어 경로만
   알리는 것이 좋다:

```bash
hearting run peer-steward prompt <이름|창> --body-file <글 파일>
```

보내면 접수 번호(ref)가 나오고, 받는 쪽이 입력받을 수 있을 때 전달된다.
같은 글을 다시 보내도 같은 번호가 나오니 중복 걱정은 없다. 단, 접수됐다고
바로 읽었다는 뜻은 아니다.

그 이름이 이 서버에 없으면 `compute-hosts.yaml`에 등록된 다른 서버에서 찾아
보낸다. 서버를 정해서 부를 때는 `74@server-a`처럼 이름 뒤에 `@서버`를 붙인다.
다른 서버에서 찾는 것은 번호 · 이름 · 세션 id뿐이다. 창 주소(`w1:p1`, `%0`)는
서버마다 따로 매긴 번호라 `w1:p1@server-a`처럼 서버를 붙였을 때만 건너간다.
같은 이름이 여러 서버에 있으면 보내지 않고 고를 주소를 보여 주고, 서버가
꺼졌거나 ssh 길이 안 열려 있으면 그 까닭을 바로 말한다. 받는 창에는
`— [74] @server-b`처럼 보낸 서버가 함께 보인다.

3. **알림 글(prompt)과 일 요청(request)은 다르다.** prompt는 읽고 끝나는
   글이다. 실제로 일을 맡길 때는 요청으로 보낸다:

```bash
hearting run peer-steward request <이름|창> --body-file <요청 파일> --title <제목>
```

요청에는 번호(`rq-…`)가 붙고 받는 쪽은 `report`로 답한다(중간 보고는
`--partial`, 거절은 `--reject <사유>`). 요청 본문은 `show`로 다시 볼 수
있고, 맡긴 일은 번호 하나로 추적된다. 그래서 "끝났어?" 하고 글을 되물을
필요 없이, 보고가 도착하면 끝난 것이다.

다른 서버의 창에도 똑같이 맡긴다. `74@server-a`처럼 이름 뒤에 `@서버`를 붙이면
되고, 보고도 같은 명령으로 돌아온다. 받은 목록에는 `rq-…@server-b`로 보인다.
답을 못 들었다는 말(`unconfirmed`)이 나오면 같은 명령을 그대로 다시 친다. 두 번
적히지 않는다. 상대 서버의 하팅이 옛 판이면 올려야 한다고 말하고 멈춘다. 토론과
작업 넘기기(`--route`)는 아직 서버를 넘지 못한다.

4. **감독 점검(steward check)이 알아서 챙긴다.** 감독 세션은 주기적으로
   (기본 2시간 간격) 맡은 창들을 점검해 결과를 감독 세션에 알려 준다: 누가
   살아 있고 끝났는지, 누가 답을 기다리는지, 오래 기다리는 일은 무엇인지
   (`next=`로 다음 행동이 적힌다), 더 맡길 일이 남아 있는지. 중간에 직접
   확인할 때도 같은 명령을 쓴다:

```bash
hearting run peer-steward steward check
```

감독 역할이 없는 세션에서는 `steward-check role=no` 한 줄만 나온다.

5. **감독 관계는 패널과 Fleet에서 본다.** 패널의 `PEERS` 줄
   (`[c7] ⚑ ─ [d4]`)이 감독과 챙김받는 세션을 보여 주고(5장), Fleet 왼쪽
   목록의 `PEERS`에서는 프로젝트별로 묶인 세션 카드와 감독·요청으로
   이어진 연결(종류와 시각)을 볼 수 있다. Fleet 행의 `⚑`도 감독 세션
   표시다.

6. **창을 닫을 때는 retire를 쓴다.** 챙기던 창을 정리할 때는 강제로 끄지
   않고 정상 종료로 내보낸다:

```bash
hearting run peer-steward retire <이름|창>
```

정상 종료 키를 보내고 끝날 때까지 기다린 뒤 창이 정리되고, 감독 관계도
함께 풀린다.

7. **옛 판 셸은 스스로 새 판으로 넘어간다.** 새 판을 설치해도 이미 떠 있던
   창은 옛 셸로 남아 보일 수 있다(Fleet 행의 `옛판` 표시). 옛 셸은 판
   링크를 감시하다가 쉬는 신호가 오면 스스로 새 판 셸로 승계하므로, 보통은
   창을 닫고 다시 열 필요가 없다. 입력칸에 쓰던 글이 있거나 팝업이 열려 있는
   등 넘어가기 안전하지 않으면 기다리고, 그 까닭이 패널의 `새 판 대기` 옆에
   짧게 보인다. 승계가 끝나면 `옛판` 표시도 사라진다.

세션 간 통신의 계약 전체는 `core/OPERATIONS.md` §5.14가 정본이다.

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
- **서버를 재부팅하면 누가 `herdr`를 칠 때까지 모든 작업이 멈춤**:
  `hearting session autostart enable`을 한 번 실행한다. 다음 부팅부터 systemd
  사용자 서비스 하나(`~/.config/systemd/user/hearting-herdr.service`)가
  `herdr server`를 켜고, Herdr가 저장해 둔 창과 대화를 다시 열면 돌던 작업이
  이어진다. 아무도 보지 않을 때도 사용량이 들기 때문에 기본은 꺼짐이다. 지금
  떠 있는 Herdr는 켤 때도 끌 때도 건드리지 않는다. `status`로 보고 `disable`로
  되돌린다. 로그인 전에 켜지려면 `loginctl enable-linger`가 필요하며, 빠져
  있으면 명령이 알려 준다. 어느 창에서 켜도 같은 파일이 된다. `PATH`에는
  하팅과 Herdr가 설치된 곳과 시스템 기본값만 적고, 나머지는 창마다 셸 설정
  (`.zshrc` 등)이 더한다. 부팅 때 공유 폴더가 아직 연결되는 중이면 끝날 때까지
  (길어야 2분쯤) 기다렸다 켠다. 폴더가 없으면 Herdr가 그 창의 대화를 열지 않기
  때문이다. 이 기다림이 없던 판에서 켠 서버와 Herdr의 설치 위치가 바뀐 서버에서는
  `enable`을 다시 실행한다.
  macOS나 컨테이너처럼 systemd 사용자 관리자가 없는 곳에서는 까닭만 한 줄로
  말하고 아무것도 하지 않는다.
- **서버가 멈춰서 Herdr 작업 공간을 다른 호스트에서 되살리고 싶음**:
  `hearting session recovery list`로 동기화된 복구 기록을 보고,
  `hearting session recovery restore --record <출처> --into <새 짧은 경로>`를
  먼저 점검(기본은 드라이런)한 뒤 `--apply`로 새 격리 루트를 만든다. 레이아웃과
  세션 ID 매핑은 기록만으로 복원되고, 대화 원본은 제한된 백업 경로에서만
  온다. `list`와 `restore --record`는 먼저 `mem sync`로 원격의 최근 상태를
  가져오고(`--no-fetch`로 끔), 실패하면 로컬 저장소를 쓴다고 표시한다.
  평소에는 systemd 사용자 타이머(60초)로
  `hearting session recovery snapshot --publish-record --cadence`를 돌려 둔다.
  레이아웃·세션 ID 기록은 바뀐 때만 쓰고(변화 없음 → 쓰기 없음, 연속 변경은
  기본 30초로 묶음), 대화 원본 전체 세대는 별도 주기(기본 30분)다. 출력은
  `saved_age`(기록)·`transcript_saved_age`(대화)·`remote`(원격 확인 나이,
  모르면 `remote-confirmation-unsupported`)를 따로 보여 주며 원격 지연 한도는
  약속하지 않는다. 절차·되돌리기·한계는
  `core/references/herdr-host-recovery.md`가 정본이다.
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
| intensity (강도) | 검토가 몇 겹 붙는지 정하는 단계 |
| field (분야) | 일의 종류 이름(코드·문서·실험·조사·계획·설계) |
| frame (틀 잡기) | 방향을 정하고 묶음의 단계 구성을 제안하는 첫 단계 |
| Fleet | 세 런타임의 모든 세션(작업자 세션 포함)을 한눈에 보는 화면 |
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

*이 글의 모든 장이 쓰였다. 세부 규칙은 각 장이 가리키는 정본을 따른다.*
