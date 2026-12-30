<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/brand/hearting-mark-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/brand/hearting-mark-light.svg">
    <img alt="Hearting" src="docs/brand/hearting-mark-light.svg" width="48" height="48">
  </picture>
</p>

<h1 align="center">Hearting</h1>

<p align="center"><strong>에이전트가 달라도, 일하는 방식은 일관되게.</strong></p>

<p align="center">
<strong>내 방식대로.</strong> 맡긴 일을 시작하기 전에 뜻을 확인하고, 고쳐 준 것과 정한 것을 기억해 다음 세션과 다른 에이전트(Claude Code, Codex, OpenCode)에도 이어 줍니다.<br>
<strong>어디서든 같게.</strong> 하팅은 이 셋 위에 얹는 층이라, 어디서든 같은 요청, 단계, 검증으로 일합니다.<br>
<strong>넘나들며, 보이게.</strong> Claude Code, Codex, OpenCode 세션이 서로 일을 맡기고, 한 세션이 셋 중 어느 쪽으로든 작업자 세션을 띄웁니다. 그 과정이 패널과 Fleet(터미널의 전체 현황판)에 보여 언제든 바로잡을 수 있습니다.<br>
<strong>기본은 단단히, 방식은 자유롭게.</strong> 분야마다 꼭 지킬 기본은 지키고, 일을 풀어 가는 방식은 묶어 두지 않습니다.
</p>

<p align="center">
  <img alt="Claude Code: 네이티브" src="https://img.shields.io/badge/Claude_Code-native-D97757?style=flat-square">
  <img alt="Codex: 네이티브" src="https://img.shields.io/badge/Codex-native-111827?style=flat-square">
  <img alt="OpenCode: 네이티브" src="https://img.shields.io/badge/OpenCode-native-2563EB?style=flat-square">
  <img alt="플랫폼: Linux, macOS" src="https://img.shields.io/badge/platform-Linux%20%7C%20macOS-4B5563?style=flat-square">
  <img alt="라이선스: MIT" src="https://img.shields.io/badge/license-MIT-059669?style=flat-square">
</p>

<p align="center"><a href="README.md">English</a> · <strong>한국어</strong></p>

<p align="center">
  <a href="#하팅-한눈에">하팅 한눈에</a> ·
  <a href="#빠른-시작">빠른 시작</a> ·
  <a href="#한-자리에서-모든-세션">한 자리에서</a> ·
  <a href="https://dmlguq456.github.io/hearting/fleet.html">Fleet 둘러보기 ↗</a> ·
  <a href="https://dmlguq456.github.io/hearting/">웹사이트 ↗</a> ·
  <a href="docs/FAQ.ko.md">자주 묻는 질문</a>
</p>

<p align="center">
  <img src="docs/fleet/seat.png" alt="web-api 프로젝트의 Claude Code 세션 [4f]. 왼쪽 예시 대화에 요청 제한을 맡기는 말, 의도 카드, Proceed, route 줄, 세션 [b2]의 일부 보고가 보입니다. 오른쪽 하팅 패널에는 프로젝트와 Git 상태, 모델과 문맥, 지금 하는 일이 보입니다. route 상자에는 2/4 execute인 요청 제한 route(code(team·standard))와 주인, 작업자, [b2]의 시험 일부 보고가 보입니다. 아래에는 메시지, 기억, 호스트 자원, 사용량이 있습니다." width="100%">
</p>
<p align="center"><sub>패널을 곁에 두고 일하는 세션 <code>[4f]</code>. route는 이 세션이 띄운 단계별 일입니다. 데모 데이터이며 대화는 예시입니다.</sub></p>

## 하팅 한눈에

하팅은 Claude Code, Codex, OpenCode 위에 얹는 작업 흐름입니다.
쓰던 에이전트 CLI를 그대로 쓰면, 하팅이 시작부터 실행, 확인, 결과, 인계까지
사용자의 뜻을 이어 줍니다. 중간에 세션이 달라져도 마찬가지입니다.

**하팅이 있는 까닭**

- **일을 한결같게 합니다.** 에이전트의 역량이 달라도 일이 사용자 뜻에서 벗어나거나 기존 흐름을 깨려 할 때 사용자의 결정이 기준이 됩니다.
- **어디서든 한 가지 방식으로 일합니다.** 쓸 수 있는 에이전트와 자원이 달라져도 일하는 흐름과 지켜보는 도구는 그대로입니다.
- **저비용 에이전트도 일을 이어 가게 합니다.** 강한 모델이 뜻과 계획을 정하고(frame), 분사(dispatch)로 저비용 작업자에게 확인할 수 있는 작은 단계를 맡깁니다.
- **에이전트가 외울 것을 줄입니다.** 하팅이 절차를 맡아 에이전트가 긴 지침을 외우지 않아도 따를 수 있게 합니다.
- **이미 있는 것을 먼저 씁니다.** 코드, 기억, 앞선 산출물에서 먼저 찾고 필요하면 바깥 사례도 살핍니다.

**요청이 지나가는 길**

- **작고 되돌릴 수 있는 수정**은 지금 세션에서 처리할 수 있습니다. 그 자리에서 고치고 확인하면 하팅이 관찰한 변경을 자동으로 기록합니다.
- **route가 필요한 일**은 누가 무엇을 하고 어떻게 확인할지 기록합니다. 필요할 때 범위를 확인받고, 주인이나 작업자를 띄우고, route가 정한 검사를 합니다. 세션이 끝나도 결과가 남고, 분사한 일이 끝나면 시작한 세션에 알림이 돌아옵니다.

| 모양 | 누가 일하나요 |
|---|---|
| `direct` | 지금 세션이 그 자리에서 한 가지 변경을 하고 확인합니다. |
| `unit` | 작업자 하나가 자료 찾기나 검토처럼 한 가지 일을 맡습니다. |
| `solo` | 주인 하나가 요청을 수행하고, route가 정한 경우 별도 검사를 받습니다. |
| `team` | 주인이 route에 적힌 단계의 작업자들을 이끕니다. |

| 장치 | 하는 일 | 어디에서 쓰나요 |
|---|---|---|
| route와 작업 등록부 | 단계와 각 실행 시도를 추적합니다. | Fleet의 **ROUTES** |
| 질문과 패널 | 정할 일을 한곳에 모으고 답을 물어본 세션에 전합니다. | 세션에서 **Ctrl+]** 또는 Fleet의 **QUESTIONS** |
| 기억 | 고쳐 준 말, 결정, 선호를 관련 있는 일에 다시 꺼내 줍니다. | `mem recall` 또는 패널의 **MEM** |
| 인계 카드 | 대화를 압축하거나 후임 세션으로 옮길 때 목표와 남은 일을 넘깁니다. | 세션에 「인계」라고 말합니다 |
| 세션 간 글과 감독 | 세션끼리 글과 번호 붙은 요청을 주고받거나 다른 세션을 지켜봅니다. | 에이전트에게 어느 세션에 맡기거나 지켜볼지 말하고, Fleet **PEERS**에서 관계를 봅니다 |
| Fleet와 패널 | 무엇이 돌고, 기다리고, 끝났는지 보여 줍니다. | `fleet`에서 전체를, 패널에서 한 세션을 봅니다 |

[빠른 시작](#빠른-시작)에서 써 보거나 [작업 흐름](core/WORKFLOW.md)과 [유지보수 원칙](AGENTS.md)을 읽어 보세요.

## 한 자리에서 모든 세션

패널은 한 세션을 따라갑니다. Fleet는 같은 기록을 읽어 Claude Code, Codex,
OpenCode의 세션과 분사한 작업자를 한꺼번에 보여 줍니다.

### 세션 옆 패널

새 설치에서는 세 하네스 모두 새 대화형 터미널에 패널을 켭니다. 옆 패널의
기본 너비는 40칸입니다. 프로젝트와 Git 상태, 모델과 문맥, 지금 하는 일, 질문,
route와 요청, 메시지, 기억, 자원과 사용량이 보입니다.

**Ctrl+]**를 누르면 패널 조작 화면이 열리고 답할 질문이 먼저 보입니다.
**Tab**으로 질문을 옮기고, **1–9**로 골라 **Enter**로 보냅니다. **STATUS**는
프로젝트 현황 문서를, **BACKLOG**는 할 일 목록을 엽니다.
`hearting session shell disable`은 새 터미널부터 패널을 끕니다.
키, 설정, 배치는 [패널 안내](docs/session-panel.md)(영어)를 보세요.

<p align="center">
  <img src="docs/fleet/panel.png" alt="web-api 프로젝트 세션 [4f]의 창에서 REPO 줄의 현황 단추를 누른 모습: 창 가운데 팝업에 프로젝트 현황 문서가 뜬다. 한 줄 요약, 정해야 할 것, 다음 할 일, 최근 닫은 일. 뒤의 대화와 패널은 회색이고, 팝업 맨 아래 줄에 STATUS, NOW, ROUTE, MESSAGES. 창의 맨 아래 줄에는 작업 폴더와 hearting 판 번호가 보입니다." width="100%">
</p>
<p align="center"><sub><b>현황 누르기</b> — 프로젝트 현황 문서가 팝업으로 전문이 뜨고 나머지는 회색이 됩니다. 데모 데이터.</sub></p>

<p align="center">
  <img src="docs/fleet/panel-focus.gif" alt="세션 [9c]의 창에서 질문에 답하는 차례: 두 질문 가운데 첫째가 패널에 장미색 테두리 상자로 서 있는 동안 키는 에이전트로 간다. Ctrl+]로 그 질문이 창 가운데 팝업으로 뜨고 나머지는 회색이 된다. Tab으로 다음 질문, 2로 둘째 선택지, Enter로 답을 보내면 팝업이 닫히고 패널에 초록 answer sent와 고른 답이 남는다." width="100%">
</p>
<p align="center"><sub><b>답하기</b> — Ctrl+] → Tab → 2 → Enter. 데모 데이터.</sub></p>

### 요청, route, 질문

| 화면에 보이는 것 | 무엇을 추적하나요 |
|---|---|
| **QUESTIONS** | 사용자의 답이나 승인을 기다리는 질문입니다. |
| **ROUTE** | 여기서 직접 하는 일(`direct`)과 띄운 일(`dispatch`), 그 단계와 작업자입니다. |
| **PEER REQUEST** | `request` 아래에 보이는, 다른 세션에 맡기거나 받은 번호 붙은 일입니다. 일부 보고는 요청을 열어 두고, 최종 보고·거절·취소는 닫습니다. |
| **MESSAGES** | 세션끼리 주고받은 짧은 글과 답입니다. |
| **PEERS** | 메시지, 요청, 감독, 인계로 이어진 세션 관계입니다. |

평소 말로 부탁하세요. “세션 [b2]에 feat/rate-limit에서 API 시험을 다시 돌리고
보고해 달라고 해줘.” 상대 세션은 세 에이전트 가운데 어느 것이어도 됩니다.
보고는 맡긴 세션으로 돌아가며, [전달 방식](#하네스와-모델)은 하네스마다 다릅니다.

<p align="center">
  <img src="docs/fleet/requests.png" alt="패널 둘이 나란히. 왼쪽은 맡긴 Claude Code 세션 [4f]: route 상자의 request 선 아래에 [b2]로 가는 화살표(상대의 하네스·모델·effort가 붙음)와 Test run, partial answer, 확인 표시 뒤에 간 방향 화살표가 붙은 끝난 검토. 그 아래 MESSAGES에 [b2]의 답과 [9c]에 보낸 메모. 오른쪽은 맡은 Codex 세션 [b2]: route 상자의 request 선 아래에 [4f]에서 온 화살표(상대의 하네스·모델·effort가 붙음)와 Test run, partial answer, 그 아래 [4f]에 보낸 답." width="80%">
</p>
<p align="center"><sub>같은 요청이 맡긴 세션(<code>[4f]</code>)과 맡은 세션(<code>[b2]</code>)의 패널에 보입니다. 데모 데이터.</sub></p>

<p align="center">
  <img src="docs/fleet/peers.png" alt="Fleet PEERS: 프로젝트별로 묶은 세션 카드와 owner의 route, 단계 표시. 아래 연결 다섯과 종류와 시각: [e8]이 [d1]에 보낸 reply, [4f]가 [9c]에 보낸 steer, [d1]이 [e8]에 보낸 steer, [4f]가 [b2]에 보낸 PEER REQUEST, [b2]가 [4f]에 보낸 reply." width="100%">
</p>
<p align="center"><sub>PEERS: 어느 세션이 어느 세션에 묻고 답하고 글을 보냈는지, 언제인지 봅니다.</sub></p>

Fleet는 세션 페이지에 그 세션의 요청을 보여 주고, **PEERS**에서 이어진 관계를
보여 줍니다. 요청을 보내려면 에이전트 세션을 쓰세요. 명령으로는
[`hearting run peer-steward`](core/OPERATIONS.md)의 `request`, `report`, `show`를 씁니다.

### Fleet: 모든 세션을 한꺼번에

Fleet는 세션을 프로젝트별로 묶고, 각각이 도는지, 멈췄는지, 사용자를 기다리는지
보여 줍니다.

<p align="center">
  <img src="docs/fleet/overview.png" alt="같은 순간의 Fleet OVERVIEW. Claude Code, Codex, OpenCode에 걸친 네 프로젝트의 세션 여덟이 보입니다. [b2]는 [4f]의 요청에 일부만 답했습니다. [d1]은 [e8]을 감독하고, [9c]는 답을 기다립니다. 아래에는 2/4 execute와 2/4 eval-asr인 열린 route 둘이 보입니다." width="100%">
</p>
<p align="center"><sub>같은 순간의 Fleet OVERVIEW: 이 기계의 모든 세션을 프로젝트별로 봅니다.</sub></p>

| 화면 | 알려 주는 것 |
|---|---|
| **OVERVIEW** | 프로젝트별 세션과 지금 하는 일, 열린 질문, 최근 결과입니다. |
| **ROUTES** | 모양, 강도, 지금 단계, 작업자입니다. `code(team·standard) · 2/4: execute`처럼 보입니다. |
| **QUESTIONS** | 무엇이 언제부터 답을 기다리고 어디에서 답하는지 보여 줍니다. |
| **RESOURCES** | 이 기계와 설정한 호스트의 CPU, 메모리, GPU 사용량과 GPU 프로세스를 가진 세션입니다. |
| **PEERS** | 이어진 세션들과 종류마다 가장 최근의 관계입니다. |

<table>
  <tr>
    <td width="50%"><img src="docs/fleet/routes.png" alt="web-api route를 그 자리에서 펼친 Fleet ROUTES: Rate limiting, staged 2/4로 execute가 돌고, owner는 Opus 5.5 xhigh, execute 작업자는 Sonnet 5.5. 단계 상자 plan 끝남, execute 도는 중, test와 report 대기, 상자마다 맡은 쪽, 시각, 관문, 산출 위치. 그 아래 eval-asr의 ml-train route."><br><sub><b>ROUTES</b> — <code>[4f]</code>의 route를 그 자리에서 펼친 모습: 단계마다 누가 맡았는지.</sub></td>
    <td width="50%"><img src="docs/fleet/questions.png" alt="QUESTIONS: Claude Code 세션이 7분째 기다리는 결정 하나와 언제부터인지, 답하는 법. Codex 세션의 오래된 승인 대기 하나. 오늘 답한 질문 셋."><br><sub><b>QUESTIONS</b> — 무엇이 답을 기다리는지, 언제부터인지, 어떻게 답하는지.</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/fleet/session.png" alt="세션 페이지: Claude Code 세션 하나의 상태, 문맥 게이지, 지금 하는 일, 그 세션의 route, OpenCode 세션 [e8]에 보낸 메시지, 쓰고 있는 GPU."><br><sub><b>세션 페이지</b> — 한 세션의 상태, 문맥, 지금 하는 일, route와 요청, 메시지와 이어진 세션, GPU — 패널과 같은 낱말로.</sub></td>
    <td width="50%"><img src="docs/fleet/resources.png" alt="RESOURCES: 호스트 둘의 GPU별 사용률과 메모리, 각 GPU 프로세스를 돌리는 세션과 명령, CPU와 메모리 사용량."><br><sub><b>RESOURCES</b> — GPU별 사용량과 각 프로세스 뒤의 세션과 명령.</sub></td>
  </tr>
</table>

패널과 Fleet는 서로를 엽니다. 세션 창에서 **Ctrl+]** 키에 이어 **f**를 누르면 그
창에서 Fleet가 열리고, Fleet의 세션 페이지에서 **Ctrl+]** 키는 정확히 그 세션의
패널을 엽니다. 좁은 터미널에서도 배치가 유지됩니다([100열 OVERVIEW](docs/fleet/narrow.png)).

```bash
fleet              # Explorer 전체 화면(curses 필요)
fleet --once       # 스냅숏 한 번, 파이프로 넘기면 일반 텍스트
fleet --json       # 같은 상태를 JSON으로(스크립트용)
```

[Fleet 세부 안내](docs/session-panel.md#fleet-details)에서 조작법과 자료를 모으는
방식을 볼 수 있습니다.

### 화면을 믿을 수 있는 이유

패널과 Fleet는 작업 등록부와 하네스별 세션 상태를 읽습니다. 어느 작업자가 멈췄는지
보여 줄 수 있고, 읽지 못한 값은 `?`로 표시합니다. 질문에 답하는 등의 동작은
사용자가 입력해야 수행합니다.

## 요청이 처리되는 방식

route에 사용자 승인이 필요하면 시작 카드에 의도, 까닭, 범위와 그 한계, 완료 기준이
나옵니다. **진행**, **수정**, **중단** 중에 답합니다. 확인한 범위는 작업과 함께
전달됩니다. 방향이 아직 열려 있으면 frame이 route를 제안하고 그때 묻는 질문으로
범위를 확인할 수 있습니다. 같은 범위를 이미 승인했다면 그 결정을 이어 씁니다.

모양은 누가 일할지, **강도**는 기본적으로 얼마나 확인할지를 정합니다.
`quick`은 작업한 쪽이 확인합니다. `standard`, `strong`, `thorough`, `adversarial`로
갈수록 확인이 깊어지며, 어떤 확인을 할지는 route의 단계가 정합니다.
**모델 예산**은 역할마다 쓸 모델과 노력 단계를 정합니다. 보통 `deep`, `balanced-deep`,
`balanced`, `light`, `mini`를 쓰며, `mini`는 작은 보조 작업에 씁니다. 기본 두 갈래
frame은 `top`을 씁니다. 실제 모델을 고르는 법은 [하네스와 모델](#하네스와-모델)을 보세요.

## 빠른 시작

Linux 또는 macOS(Windows의 Git Bash는 실험적), Git, `curl` 또는 `wget`, PyYAML이
있는 Python 3.11 이상이 필요합니다. Claude Code, Codex, OpenCode 중 하나 이상을
설치하고 로그인하세요. CI는 Ubuntu에서 설치를 확인합니다. 필요한 도구를 준비하는
법은 [빠른 시작 안내](docs/QUICKSTART.ko.md#시작-전에)를 보세요.

```bash
curl -fsSL https://github.com/dmlguq456/hearting/releases/latest/download/install.sh | sh
~/.local/bin/hearting runtime doctor --runtime all --strict
```

Claude Code만 쓰려면 `sh` 뒤에 `-s -- --runtime claude`를 붙이고 `runtime doctor`에
`--runtime claude`를 씁니다. 릴리스 설치기는 아카이브의 SHA-256을 확인하고
`hearting`, `fleet`, `fleet-monitor`, `mem`, `compute-hosts`를 `~/.local/bin`에 둡니다.
아래 짧은 명령을 쓰려면 이 폴더를 `PATH`에 넣으세요. [작업자 권한 안내](docs/FAQ.ko.md#백그라운드-작업자는-어떤-권한을-갖나요)도 참고할 수 있습니다.

### 처음 5분

1. **위 두 줄로 설치합니다.** `runtime doctor`가 빠진 선택 요소를 알려 줍니다.
2. **Git 프로젝트 안에서 에이전트 CLI를 열어** 패널을 봅니다.
3. **작은 일을 맡깁니다.** “인사 출력의 오타를 고치고 기존 시험을 돌린 뒤 diff를 보여줘.” 패널의 `NOW`가 일을 따라갑니다.
4. **세션을 하나 더 열고** **Ctrl+]** 다음 **f**를 눌러 Fleet에서 두 세션을 봅니다.
5. **일을 넘깁니다.** 두 번째 세션의 번호를 써서, 그 세션에 시험을 다시 돌리고 보고해 달라고 첫 세션에 말합니다.
6. **결과는** `hearting reports`나 프로젝트의 `.agent_reports/` 폴더에서 확인합니다.

작은 변경은 그 자리에서 할 수 있습니다. 주 작업 폴더에서 소스를 바꾸는 route는
`<project>-wt/<name>`에 별도 Git 작업 폴더를 준비하거나, 이미 승인된 작업 폴더를
다시 씁니다. [빠른 시작 안내](docs/QUICKSTART.ko.md)에서 예를 따라 해 보세요.

### 업데이트와 상태

```bash
hearting runtime status --runtime all   # 활성 릴리스, 최신 여부, 세션을 다시 열어야 하는지
hearting update                         # 새 릴리스를 준비·검증한 뒤 전환, 실패하면 되돌림
hearting connect                        # 일을 맡길 에이전트 CLI와 Herdr: 설치, 로그인, 연결
hearting config status                  # 사용자가 소유한 모든 설정 파일과 그 상태
hearting session shell status           # 새 터미널이 패널과 함께 열리는지
hearting session recovery list           # 다른 호스트가 올린 Herdr 레이아웃 복구 기록(복원: core/references/herdr-host-recovery.md)
```

업데이트 뒤 열린 세션에 필요한 조치는 `runtime status`가 알려 줍니다. OS가
지원하면 설치기가 매일 업데이트 확인을 등록합니다. 예약 확인을 끄려면 원하는
릴리스의 설치기에 `--no-auto-update`를 붙이세요. `hearting update --version <태그>`는
판을 고정하고, `hearting update --version latest`는 다시 최신 판을 따라갑니다.
자세한 내용은 [릴리스 정책](docs/RELEASE_POLICY.md)을 보세요.

## 산출물과 기억

하네스와 작업 폴더는 프로젝트의 산출물 루트를 함께 씁니다. 기본은 `.agent_reports/`입니다.
기록을 남기는 작업은 `campaigns/<campaign>/<cycle>/artifacts/`에 결과를 둘 수 있고,
작은 변경은 캠페인의 하루 일지(`journals/YYYY-MM-DD.md`)에 남을 수 있습니다. 자동
기록은 하팅이 본 변경 파일, 확인 명령, 마지막 답을 담습니다. 끄려면
`HEARTING_AUTO_RECORD=off`를 설정하세요. 검증 결과는 보고서에서 확인합니다.

`hearting reports`로 결과를 보고, `hearting open <번호 또는 검색어>`로 하나를 열고,
`hearting view`로 로컬 뷰어를 띄웁니다. 에이전트는 `hearting show <페이지>`로 HTML
페이지를 건넵니다.

고쳐 준 말, 결정, 선호는 세 하네스가 함께 쓰는 로컬 SQLite 저장소 하나에 남습니다.
새 세션에는 짧은 기억 요약이 나올 수 있습니다. 검색 대상인 입력마다 후보가 둘까지
나오고, 에이전트는 관련 있는 기록의 전문을 읽은 뒤 씁니다.
`mem recall "naming convention"`으로 찾을 수 있습니다. 기억은
[교환](docs/INSTALL_LAYOUT.md#shared-memory-exchange)에 참여하기 전까지 기계 안에 머뭅니다.

세션을 정리할 때는 인계 카드를 남긴 뒤 하네스의 압축 기능으로 대화를 줄입니다.
자세한 내용은 [기억](core/MEMORY.md)과 [세션 정리](capabilities/session-tidy.md)를 보세요.

## 하네스와 모델

| 하네스 | 하팅이 그 하네스 고유의 발견 경로로 더하는 것 |
|---|---|
| Claude Code | Skill, agent, command, hook |
| Codex | Skill, custom agent, mode, hook |
| OpenCode | Skill, agent, command, 로컬 guard plugin |

세 하네스가 같은 기능 목록, 패널, 요청, Fleet를 씁니다. 하팅은 설치한 여러 하네스에
작업자와 검토를 나누어 맡길 수 있습니다. 세션 간 메시지나 보고는 다음 길로 닿습니다.

| | Claude Code | Codex | OpenCode |
|---|---|---|---|
| 하팅 세션 셸 안 | 쉬고 있고 입력창이 비면 셸에서 전달 가능 | 셸 또는 자체 스레드 대기열 | 쉬고 있고 입력창이 비면 셸에서 전달 가능 |
| 하팅 세션 셸 밖 | 다음 해당 훅이 돌 때 | 세션 자체 스레드 대기열 | 다음 해당 플러그인 콜백 때 |
| 지켜보는 세션의 알림 | 훅으로 받습니다 | 지켜보는 쪽이 확인되면 대기열로 받습니다 | 지켜보는 쪽이 확인되고 전달 경로가 있으면 플러그인으로 받습니다 |

하네스마다 `<runtime-home>/agent-config/models.conf`로 예산을 모델에 연결합니다.
설치할 때 사용자 소유 파일을 한 번 만듭니다. 업데이트나 새로 고침 때 모델 항목이
같은 계열의 새 모델을 따라갈 수 있습니다. 계속 쓸 모델은 `keep`으로 표시하세요.

```bash
hearting model set codex light <model>[@effort]
hearting model get claude context-window --json
hearting model set claude context-window 800000
```

설치 기본 문맥 예산은 Claude Code와 OpenCode가 800,000 토큰, Codex가 1,000,000
토큰입니다. 새로 시작할 때 적용을 요청하는 값이며, 실제로 쓸 수 있는 양은 하네스와
모델이 제한할 수 있습니다. [모델 설정 안내](core/MODEL_CONFIG.md)와
[응답 시간과 토큰 실측](docs/FAQ.ko.md#작업-하나에-얼마가-드나요)을 보세요.

## 선택 기능

- **Herdr 또는 tmux**로 터미널 칸과 다른 세션의 창을 관리합니다. 데스크톱의 질문 알림에는 `notify-send`를 쓸 수 있습니다.
- **연산 호스트**를 Fleet에 추가합니다. `compute-hosts`는 `${XDG_CONFIG_HOME:-~/.config}` 아래 `hearting/compute-hosts.yaml`을 읽습니다.
- **외부 산출물 도구**를 연결해 완성한 산출물을 건넬 수 있습니다.
- **기계 간 기억 교환**은 [산출물과 기억](#산출물과-기억)을 보세요.

## 하팅이 하지 않는 것

| 하지 않는 것 | 대신 |
|---|---|
| 에이전트 CLI를 대체하기 | Claude Code, Codex, OpenCode는 벤더 소유 그대로이고, 하팅은 각 하네스 고유의 발견 경로로 더해집니다 |
| 자격 증명, 세션, 로그, 하네스 데이터베이스의 소유권 가져오기 | 각 하네스가 소유합니다 |
| 설치할 때 셸 시작 파일 고치기 | `~/.local/bin`을 `PATH`에 넣는 일은 사용자가 합니다 |
| 설치만으로 GPU 작업을 예약하거나 원격 에이전트 띄우기 | 연산은 사용자가 지정한 호스트에서만 돕니다 |
| 메모리를 기본으로 어딘가에 보내기 | 교환에 참여하기 전까지 메모리는 로컬에 머뭅니다 |
| 요금 추정하기 | 패널과 Fleet는 하네스가 알려 주는 사용량 한도와 토큰 수를 보여 줄 뿐, 청구액이나 한도 예측이 아닙니다 |

## 하팅 개발

```bash
git clone https://github.com/dmlguq456/hearting.git ~/hearting
cd ~/hearting
./tools/install/harness.sh runtime activate --runtime all
git config core.hooksPath tools/git-hooks
```

공통 동작은 `core/`, `capabilities/`, `roles/`에서 시작합니다. `adapters/` 아래
세 어댑터는 그것을 동등하게 투영한 것이며, 하팅의 목적과 유지보수 원칙은
[AGENTS.md](AGENTS.md)에 있습니다. 공통 정의를 바꾼 뒤에는 `python3 tools/generate.py`로
생성물을 다시 만들고 `python3 tools/generate.py --check`와
`./tools/check-adaptation-boundary.sh`로 검사합니다. 풀 리퀘스트를 열기 전에
[CONTRIBUTING.md](CONTRIBUTING.md)(영어)를 읽어 주세요.

## 문서

| 목적 | 문서 |
|---|---|
| 목적과 유지보수 원칙 | [AGENTS.md](AGENTS.md) |
| 첫 작업, 자주 묻는 질문, 기여 | [QUICKSTART.ko.md](docs/QUICKSTART.ko.md), [FAQ.ko.md](docs/FAQ.ko.md), [CONTRIBUTING.md](CONTRIBUTING.md) |
| 세션 패널: 키, 설정, 배치, 하네스별 세부 | [docs/session-panel.md](docs/session-panel.md)(영어) |
| 전체 구조 한눈에 | [MANUAL.md](docs/MANUAL.md) |
| 처음 쓰는 순서대로 읽는 사용 설명서 | [MANUAL.ko.md](docs/MANUAL.ko.md) |
| 설치와 하네스별 투영 | [INSTALL_LAYOUT.md](docs/INSTALL_LAYOUT.md) |
| 릴리스와 버전 | [RELEASE_POLICY.md](docs/RELEASE_POLICY.md) |
| Capability와 role | [capabilities/README.md](capabilities/README.md), [roles/README.md](roles/README.md), [roles/MODES.md](roles/MODES.md) |
| 경로 선택과 산출물 | [core/WORKFLOW.md](core/WORKFLOW.md), [core/CONVENTIONS.md](core/CONVENTIONS.md) |
| Git, worktree, 분사, Fleet, 세션 간 요청 | [core/OPERATIONS.md](core/OPERATIONS.md) |
| 메모리 | [core/MEMORY.md](core/MEMORY.md) |
| Hook과 설계 원칙 | [core/HOOKS.md](core/HOOKS.md), [core/DESIGN_PRINCIPLES.md](core/DESIGN_PRINCIPLES.md) |

## 라이선스

[MIT](LICENSE)

<sub>이 문서는 유지보수 기준인 [README.md](README.md)의 한국어 번역입니다. 명령, 경로, 설정 키와 식별자는 영문 원문을 기준으로 합니다.</sub>
