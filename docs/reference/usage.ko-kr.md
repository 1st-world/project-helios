언어: [English](usage.md) | ***한국어***

[README](../../README.ko-kr.md) · ***사용 가이드*** · [아키텍처와 저장 형식](architecture.ko-kr.md) · [API](api.ko-kr.md)

# 상세 사용 가이드

Helios `0.6.0-alpha`의 사용자 기준 상세 동작을 설명합니다. 설치와 기본 시작 절차는 [README](../../README.ko-kr.md)를 참고합니다.

## 연결과 모델

**Settings → Connections → New profile**에서 **Profile name**, 실제 **Deployment name**(모델 카탈로그 이름이 아님), **Foundry endpoint**, **API key**를 입력해 프로필을 만듭니다. 첫 프로필은 새 채팅의 기본값이 되며, 목록에서 **Set as default**로 바꿀 수 있습니다(**Default** 배지로 구분).

**Foundry endpoint**에는 개별 `/responses` 호출 주소, Azure Portal 화면, Azure Resource Manager 관리 주소 대신 리소스 또는 Foundry 프로젝트의 API 기준 주소(끝에 `/openai/v1/` 포함 가능)를 입력합니다. 주소 조합 규칙은 [Endpoint 처리](api.ko-kr.md#endpoint-처리)를, 저장 형식 예시는 [profiles.example.json](../../profiles.example.json)을 참고합니다. 프로필을 저장하면 연결 정보가 로컬에 저장되며 실제 API 호환성과 권한은 요청 시 확인됩니다. 모델 용량, 가격, 메모리를 설정하지 않아도 기본 채팅을 시작할 수 있습니다.

- **대화별 모델 선택**: 새 초안은 열릴 때 현재 기본 프로필을 가져오며 이후 기본값을 바꿔도 기존 대화나 이미 선택한 초안은 바뀌지 않습니다.
- **저장 및 충돌 처리**: 모델 선택을 저장하는 중에 전송하면 저장 결과를 기다립니다. 저장 실패나 다른 탭의 변경이 감지되면 현재 선택을 다시 확인하고 질문 초안을 보존하며 자동 재전송하지 않습니다. 선택을 확인할 수 없으면 **Conversation model**에서 **Reload selection**을 선택합니다.
- **삭제된 프로필**: 삭제된 선택은 **Unavailable model**로 표시하며 다른 프로필로 자동 대체하지 않습니다. 첨부 검사도 대화에서 선택한 모델과 설정을 사용합니다.

## 채팅, 응답, 컨텍스트

### 답변 생성 중

**Send**를 누르면 상태 표시가 준비, 모델 응답 대기, 본문 수신, 마무리 단계와 경과 시간을 완료 전까지 보여 줍니다. 준비 중에도 중지할 수 있어 중복 전송을 막으며, 제출 전 취소 시 다른 입력을 덮어쓰지 않고 질문 초안을 복원합니다.

- **메모리 요약 준비**: 별도 요약 호출이 시작되면 **Generating memory summary · Additional model call**을 표시하며 추가 비용이 발생할 수 있습니다. 이전 메시지를 평가한 뒤에는 **Waiting for model**에 **Using conversation memory** 또는 **Using original history**를 함께 표시합니다. 답변 시작 전 중지하면 질문을 복원하고 이미 보고된 사용량을 유지합니다.
- **중지와 진행 버튼**: 생성 중 입력 창 오른쪽의 **Send**는 같은 위치에서 **Stop**으로 바뀌고, **Work tools** 실행에는 그 왼쪽에 **Pause after current step**이 나타납니다. 일반 응답을 중지하면 받은 본문과 공개 요약을 미완료 결과로 잠시 표시하며(대화를 다시 열거나 새 질문을 보내면 제거되고 저장 이력에서는 제외), 재생성을 취소해도 이전 답변은 보존합니다. 취소해도 보고된 사용량이나 비용을 차감하지 않으며 사용량이 보고되지 않은 호출은 `0` 대신 알 수 없음으로 남습니다.
- **여러 대화에서 응답 생성**: 메시지를 보낸 뒤 다른 대화로 이동하거나 새 대화를 시작해도 전송한 대화의 응답은 계속 생성됩니다. 해당 대화로 돌아가 진행 상황을 확인하고 그 응답에 **Stop**이나 **Pause after current step**을 사용할 수 있습니다.

### 공개 추론 요약

지원하는 Deployment에 대해 **Settings → Connections → 프로필 → Context & memory → Input & output → Reasoning summary**에서 **On**을 선택하면 공개 추론 요약을 요청합니다(기본값 **Off**). 모델명이나 추론 토큰 수로 지원을 추측하지 않으며, 미지원 요청도 옵션을 빼고 자동 재요청하지 않고 일반 오류로 처리합니다. 이 설정은 별도 대화 메모리 요약 호출에는 적용하지 않습니다.

공개 요약이 도착하면 답변 위에 **Reasoning summary**가 열려 상태, 경과 시간, 펼침 토글을 한 헤더에 표시하고 최종 답변이 시작될 때 한 번 자동으로 접습니다. 생성 중 직접 접거나 전환 후 다시 펼친 상태는 유지하며, 본문 복사에는 최종 답변만 포함합니다. 긴 기록은 내부에서 스크롤하고 저장된 기록은 접힌 상태로 시작하며, 요약이 없는 일반 답변에는 빈 섹션을 만들지 않습니다. **Explore project**가 실제 도구를 호출하면 공개 요약은 별도 섹션 대신 **Work process** 안에 모아서 표시합니다.

### 컨텍스트 사용량

**Conversation model** 옆의 **Context usage**를 열면 작성 중인 입력, 선택한 첨부, 적용할 이력이나 저장 요약, 재사용 가능한 첨부 사본과 도구 관찰 결과, Workspace 개요, 앱 지침, 켜진 도구 정의를 포함한 다음 메시지의 입력 추정치를 확인합니다. 입력을 멈추고 약 1.5초 후 또는 팝오버를 열 때 즉시 갱신되지만, **Send** 후 메모리 요약을 생성하는 등 준비 과정에서 실제 입력이 달라질 수 있습니다.

**Declared maximum input**은 단독으로 비율 기준이 되며, **Declared context window**는 적용 중인 **Output limit**이나 **Declared maximum output**이 있어야 입력 한도를 계산합니다(둘 다 있으면 더 작은 값 사용). 컨텍스트 창만 설정하면 팝오버는 토큰 수만 표시하며, 전송 전 검사에는 **Input budget**과 **Input check**를 적용합니다. 생성 중에는 Work tools 후속 호출을 포함해 호출별 입력을 추정하고 Provider 보고치가 오면 그 값으로 갱신하며, **Conversation usage**는 호출 간 합계를 보여 줍니다. 일시 중지 중에는 선택한 모델로 재개할 때의 입력을 추정합니다. 계산식은 [컨텍스트 사용량 추정 API](api.ko-kr.md#컨텍스트-사용량-추정-api)를 참고합니다.

## 입력, 출력, 메모리 설정

**Settings → Context & attachments**는 앱 공통 기본값, **Connections → 프로필 → Context & memory**는 프로필별 설정입니다. 프로필은 앱의 **Input budget**과 **Input check**를 덮어쓸 수 있으며, **Output limit**은 앱과 프로필에 명시한 값 중 작은 쪽을 적용합니다. **Saved effective policy**는 현재 적용 정책을, **Draft effective policy**는 마지막으로 저장한 앱 설정 기준의 미리 보기를 보여 줍니다.

각 요청은 시작 시 연결, 모델, 가격, 정책을 고정합니다. 기본 프로필 변경, 다른 프로필의 추가·수정·삭제, 표시 이름 변경, 동일 값 재저장으로는 진행 중 요약이나 일시 중지 작업이 무효화되지 않으며, 사용 중인 프로필의 실제 요청 설정 변경이나 삭제만 해당 프로필의 권한을 철회합니다. 한 번 철회된 권한은 값을 되돌려도 복구되지 않습니다.

### 입력과 출력

| 설정 | 새 설치의 기본값 | 의미 |
| --- | --- | --- |
| **Input budget** | **No input limit** | 로컬 입력 토큰 예산을 두지 않습니다. |
| **Input check** | **Warn** | 입력 예산이 있을 때 추정이 한도를 넘으면 경고하고 진행합니다. |
| **Output limit** | **Provider default** | 앱이나 프로필의 명시적 출력 토큰 상한을 보내지 않습니다. |
| **Conversation memory** | **Off** | 자동 요약 없이 원본 대화 이력을 사용합니다. |
| **Deployment information** | **Unknown** | 모델 용량을 자동으로 추측하거나 조회하지 않습니다. |

**Custom budget**은 입력 추정 토큰 허용량을 지정합니다. **Warn**은 초과해도 진행하고, **Block**은 로컬에서 차단하며, **Off**는 입력 예산 검사를 건너뛰되 출력 제한, 첨부 검사, 메모리 설정은 계속 적용합니다. 출력 제한은 답변과 요약(추론 토큰 포함)에 적용되며 용량 정보만 기록하는 **Declared maximum output**과 별개입니다.

이전 버전에서 가져온 정책은 **Input budget**에 **Previous policy**로 표시될 수 있으며, 새 예산 정책을 저장할 때까지 기존 규칙을 유지합니다.

### 대화 메모리

대화 메모리는 오래된 대화를 요약해 이후 요청에서 원문 일부 대신 사용하는 선택 기능입니다. 원본 메시지는 유지되며 요약 생성 시 **추가 유료 API 호출**이 발생합니다.

1. 프로필의 **Deployment information**에서 확인한 용량을 **Declared maximum input** 또는 **Declared context window**에 입력합니다.
2. 컨텍스트 창 크기를 입력했다면 **Summary output headroom**, 적용 중인 **Output limit**, **Declared maximum output** 중 하나가 있는지 확인합니다(위 순서로 우선 적용).
3. **Conversation memory**를 **On**으로 바꾸고 **Draft effective policy**에서 생성 준비 상태를 확인한 뒤 저장합니다. 용량 정보가 부족하면 새 자동 요약을 만들지 않지만 허용된 저장 메모리는 계속 사용할 수 있습니다.

최대 입력과 컨텍스트 창에서 출력 여유를 뺀 값을 모두 구할 수 있으면 더 작은 값을 사용하며, 최대 입력만 있으면 그 값으로 계획하고 입력·출력 공유 용량은 미확인으로 표시합니다. **Summary output headroom**은 메모리 계획에만 적용됩니다.

앱 전체 요약 동작은 **Settings → Context & attachments → Memory summaries**에서 선택합니다.

| 설정 | 기본값 | 의미 |
| --- | --- | --- |
| **Use saved summaries** | **On** | 허용된 저장 메모리를 최근 메시지와 함께 보냅니다. **Off**면 원문을 보내고 저장 요약과 다른 설정을 보존합니다. |
| **Generate summaries** | **On** | 새 자동 요약 생성을 허용합니다. **Off**여도 허용된 저장 요약은 사용할 수 있습니다. |
| **Background checks** | **On** | 위 두 설정이 모두 **On**일 때 완료된 답변 뒤 요약을 검사합니다. **Off**면 사전 생성만 허용합니다. |

**Use saved summaries**를 **Off**로 바꾸면 종속된 생성 및 백그라운드 스위치가 비활성화되지만 저장된 선택은 유지되며, **Generate summaries**를 **Off**로 바꾸면 백그라운드 검사가 비활성화됩니다. 생성과 백그라운드 전환은 이미 준비된 메모리 입력을 철회하지 않지만, **Use saved summaries**를 **Off**로 바꾸면 제출 전 요청을 원문으로 다시 준비하고 메모리를 사용한 도구 실행은 추가 동작 전에 중지합니다. 채택 전에 생성 권한이 철회된 요약 결과는 폐기하며 이미 발생한 사용량은 유지합니다. 명시적 일회성 복구는 해당 재시도에만 허용되며 자동 백그라운드 검사를 켜지 않습니다.

백그라운드 검사에서 요약을 시작하면 해당 대화의 입력 창 위에 **Updating conversation memory**가 표시되며 그 사이에도 계속 입력하고 전송할 수 있습니다. 저장에 성공하면 **Memory updated**가 잠시 나타나며, 실패 시에는 미갱신 안내를 표시하고 호출 이력은 **Settings → Usage & costs → Call history**에 기록합니다.

| **Summary tuning** 설정 | 기본값 | 의미 |
| --- | --- | --- |
| **Summary work budget** | 262,144토큰 | 요약 호출 한 번의 입력 추정 예산(선언한 배포 용량도 함께 적용). |
| **Summary trigger** | **Automatic** | 선언한 입력 허용량의 90%에서 시작(직접 지정한 값도 해당 허용량 이내로 적용). |
| **Recent history target** | 65,536토큰 | 유지할 최근 원문의 선호량(완전한 턴 경계로 보존하며 완료된 Work tools 관찰 결과 포함). |
| **Summary call limit** | 8 | 한 번의 요약 작업에서 허용하는 최대 API 호출 수. |

자동 요약 후보는 구성된 입력을 실제로 줄이는 경우에만 채택하고 그렇지 않으면 폐기하며, 이미 수행한 호출 사용량은 유지합니다. 세부 계획 비율은 [메모리 요약 계획](architecture.ko-kr.md#메모리-요약-계획)을 참고합니다.

### 토큰 추정

로컬 추정은 검증된 `o200k_base` 어휘 파일을 우선 사용하며, 없으면 `o200k_base` 대비 텍스트를 과소 추정하지 않도록 설계한 **Script-aware estimate**를 사용합니다. 도구 호출과 결과를 재전송할 때는 도구 이름, 인자, 결과 본문과 요청 형식 여유분을 합산하며 요청 형식과 이미지, PDF 토큰 수는 근삿값이므로 Provider의 실제 과금과 다를 수 있습니다.

Helios를 실행하는 컴퓨터의 **Settings → Context & attachments → Token estimation**에서 **Download vocabulary**(검증 실패 시 **Repair vocabulary**)를 눌러 공개 어휘 파일을 네트워크로 내려받아 검증한 뒤 설치하거나, 터미널에서 운영 체제에 맞는 명령을 실행합니다. 모델 API 호출 없이 다운로드하며 설치를 마치면 오프라인에서도 사용할 수 있습니다.

**Windows**

```powershell
.\.venv\Scripts\python.exe -m services.token_estimator --download
```

**Linux 또는 macOS**

```sh
./.venv/bin/python -m services.token_estimator --download
```

어휘 파일은 요청 시에만 내려받으며 설치를 마치면 오프라인에서도 사용할 수 있습니다. 프로필별 추정 방식은 **Saved effective policy**에 표시됩니다.

### 오류와 재요청

Provider 거절 뒤 입력 자동 축소, API 전환, 자동 재요청은 수행하지 않습니다. 오류 안내는 관련 설정 화면과 연결되며 실패, 미완료, 취소된 호출의 알려진 사용량을 보존합니다(미보고 사용량은 `$0`으로 간주하지 않습니다).

컨텍스트 초과 뒤 **Summarize once & retry…**가 표시되면 호출 범위와 비용 안내를 확인하고 실행할 수 있습니다. 이 요약은 해당 재시도에만 적용되며 자동 메모리를 켜지 않고, 재생성에 실패해도 기존 답변을 덮어쓰지 않습니다.

## Workspace와 첨부

새 대화는 Workspace를 연결하지 않은 채 시작하며, 첫 메시지를 보낼 때 폴더 선택을 대화에 저장해 재시작 후에도 복원합니다. **Workspace**에서 Helios 실행 컴퓨터의 폴더를 고르거나 연결을 해제할 수 있습니다. **Browse**는 네이티브 폴더 선택 창을 열며(열려 있는 동안 **Stop**으로 전환), 절대 경로를 직접 입력할 수도 있습니다. **Apply**는 현재 대화에만 적용되며, 응답 생성 중에는 입력 창의 **Stop**으로 중지하고 정리가 끝난 뒤 폴더를 바꿉니다.

기본 Workspace 폴더는 자동 생성하지 않으며, 저장된 폴더가 이동하거나 삭제되어 접근할 수 없으면 **Workspace**에 **Unavailable**이 표시됩니다.

- **프로젝트 문맥 개요**: 폴더를 연결할 때 파일을 생성하지 않고 경로와 제외 정책 상태를 확인합니다. 연결된 대화의 메시지에는 프로젝트 이름과 최상위 항목 개요(최대 32개 항목, 8 KiB)가 자동 포함되며 **Workspace → Preview context**에서 미리 볼 수 있습니다. 개요는 새 메시지와 재생성마다 갱신되며 하위 폴더를 재귀 탐색하거나 파일 본문을 자동 전송하지 않고, 연결을 해제해도 기존 이력이나 메모리의 내용은 지워지지 않습니다.
- **자동 읽기 제외 규칙**: **Workspace → Automatic reading**의 **Exclude hidden paths**는 점으로 시작하는 파일과 폴더, Windows 숨김·시스템 경로를 제외합니다. 초깃값은 **Off**이며 대화별로 저장됩니다. Git 메타데이터, 링크, Helios 런타임 데이터는 항상 보호됩니다.
- **사용자 지정 제외 규칙**: Workspace 루트에 UTF-8 `.heliosignore`를 둡니다. 대소문자를 구별하는 `.gitignore` 형식의 패턴을 사용하며, 부모 폴더에 접근할 수 있으면 `!`로 경로를 다시 포함할 수 있습니다.

**Attach → Add files**는 Helios 실행 컴퓨터의 파일 선택 창을 엽니다(Workspace 연결 시 해당 폴더에서 시작). **Selected files**에 파일명과 메타데이터가 표시되며 **Attach files**로 로컬 검사를 마친 뒤 적용합니다(경고가 있을 때는 확인 후 **Attach anyway**로 진행). 선택 중에는 **Add files**가 **Stop**으로 바뀌며, **Cancel**, 닫기 X, 백드롭 클릭, `Escape`는 미적용 변경이 있을 때 확인을 요청하고 취소·실패 시 이전 첨부를 보존합니다.

첨부 파일은 전송된 메시지에 저장되며(전송 실패 시 입력 창에 유지), 해당 메시지가 요약되지 않은 원본 이력에 남아 있는 동안 한도 안에서 최신 턴 우선으로 UTF-8 텍스트와 Office 내용을 복원해 전달합니다. 메모리 요약으로 대체된 메시지는 요약된 사실만 남으므로, 이전 첨부 사본(이미지·PDF 포함)을 다시 보내려면 **Use in next message**를 사용하거나 **Add files**로 원본을 다시 첨부합니다. 참조가 없는 사본은 **Storage cleanup**에서 정리할 수 있으며, 연결이 사라진 구형 Workspace 경로 첨부는 **Unavailable**로 표시됩니다.

### 지원하는 첨부 형식

| 형식 | 모델에 보내는 내용 |
| --- | --- |
| UTF-8 텍스트 | 읽은 본문 텍스트(UTF-8 BOM 지원). |
| PNG, JPEG, WebP, 정적 GIF | 로컬 검사 후 원본 이미지 입력(애니메이션 미지원). |
| PDF | 로컬 구조 및 페이지 검사 후 원본 파일 입력(로컬 텍스트 추출 불필요). |
| DOCX | 제목 계층, 중첩 목록, 표 셀 위치를 포함한 원래 순서의 본문과 별도 표시된 머리글·바닥글. |
| XLSX | 시트와 주소별 저장 셀, 수식과 저장된 결괏값 또는 오류. |
| PPTX | 슬라이드 텍스트와 표(그룹 도형 내부 포함), 발표자 노트, 이미지 대체 텍스트, 저장된 차트 데이터. |

Office 첨부는 텍스트와 저장된 데이터를 읽으므로 시각 배치나 레이아웃을 보내려면 PDF나 이미지를 사용합니다. 암호화된 문서와 미지원 바이너리는 거절되며 실제 이미지·PDF 지원 여부는 Deployment에 따릅니다. 첨부 검사는 XLSX의 누락·오류 수식과 PPTX의 미지원 차트 데이터를 안내합니다.

### 로컬 파일 제한

**Settings → Context & attachments → Attachment resource limits**에서 조정할 수 있으며, **File selection**은 개수와 원본 크기를, **Local processing**은 읽기·추출 한도를 모델 용량과 독립적으로 제한합니다. 환경과 디코더 한도가 더 낮을 수 있으며 한도를 넘긴 파일은 자르지 않고 오류로 알립니다. 중지는 협력적이므로 실행 중인 파일 시스템이나 파서 호출이 즉시 멈추지 않을 수 있습니다.

| 항목 | 기본값 |
| --- | --- |
| **Attachments per selection** | 50개 |
| **Original bytes per file** | 49,999,999바이트 |
| **Original bytes per selection** | 49,999,999바이트 |
| **Text bytes per file** | 4,194,304바이트 (`4 MiB`) |
| **Expanded bytes per Office file** | 134,217,728바이트 (`128 MiB`) |
| **ZIP entries per Office file** | 10,000개 |
| **Decoded pixels per image** | 50,000,000픽셀 |
| **Inspected pages per PDF** | 1,024페이지 |
| **Stored cells per XLSX** | 100,000개 (빈 셀 제외, 저장 셀만 집계) |

## Work tools

### Explore project와 Edit files

Workspace를 연결하고 **Tools → Explore project**를 켜면 해당 대화에서 읽기 전용 탐색을 허용합니다. 선택은 응답 간 유지되고 앱 재시작 후에도 복원되며, 직접 끄거나 Workspace 폴더 또는 **Automatic reading** 옵션을 바꾸면 해제됩니다(새 채팅은 **Tools** 꺼짐 상태로 시작). 재생성과 메시지 편집 후 응답에는 현재 선택을 적용합니다.

Windows의 로컬 고정 NTFS 드라이브에서 **Tools → Edit files**를 켜면 모델이 기존 폴더 안에서 UTF-8 텍스트 파일을 선택해 편집, 생성, 삭제, 이름 변경을 제안할 수 있습니다. 대화별 저장과 초기화 기준은 동일합니다. 편집을 켜면 **Explore project**도 함께 켜지고, 편집을 끄면 이전 탐색 설정으로 돌아갑니다. 개별 변경이나 변경 묶음을 검토하고 승인하면 Workspace에 바로 반영됩니다.

Helios는 변경 전 파일 전체와 보안 정보를 로컬 `data/work_runs.sqlite3`에 보관할 수 있습니다. 이 데이터베이스와 백업도 프로젝트 파일처럼 보호하세요. 대화를 삭제해도 복구에 필요한 기록은 남을 수 있습니다.

- **효율적인 요청 방법**: 특정 파일을 읽을 때는 Workspace 기준 상대 경로를 적거나, 파일명 또는 일부 문자열(예: `static/` 아래 `script`나 `scrp`)로 검색할 수 있습니다. 후속 질문에서는 저장된 관찰 결과를 참고할 수 있으며 현재 내용을 다시 읽으려면 **Explore project**를 켜거나 파일을 첨부합니다.
- **Tools → Settings**: **Apply**를 누르면 페이지를 새로 고칠 때까지 모든 대화의 새 실행에 설정이 적용됩니다. 재개하는 작업은 시작할 때의 설정을 유지합니다. **Run limits & targets**의 각 칸은 비워 둘 수 있습니다. 모델 호출 한도에는 최종 답변 호출이 포함되며 활성 시간과 비용 목표는 단계 사이에 확인합니다. 메모리 요약은 별도 한도와 집계를 따릅니다.
- **Read approval**: 기본값은 **Automatic**입니다. **Ask before each read**를 선택하면 허용된 폴더 목록 조회, 검색, 파일 읽기마다 실행을 보류합니다. **Work process** 옆에서 동작과 범위를 확인할 수 있습니다. **Approve read**는 해당 동작을 한 번 승인합니다. **Deny read**는 해당 동작과 같은 모델 응답의 후속 동작을 건너뛴 뒤 이미 확인한 근거가 유효하면 이어갑니다. **Discard run**은 실행을 종료합니다. 새로 고침 후에도 승인 대기가 남으며 대기가 끝나면 입력 창을 다시 사용할 수 있습니다. 실행 전에 대상이 바뀌면 갱신된 내용을 검토한 뒤 다시 승인합니다. 대기 시간은 활성 시간에 포함하지 않습니다.
- **On Workspace changes**: 기존 조회 결과가 오래되면 기본값인 **Refresh evidence**는 영향을 받은 근거를 갱신하고 계속 진행합니다. **Pause for review**는 사용자가 재개할 때까지 기다립니다. **Ask before each read**에서는 일시 중지로 고정되며 재개 시 개요만 갱신합니다. 파일을 다시 읽으려면 새 승인이 필요합니다. **Edit files**에서는 충돌로 승인된 변경을 시작할 수 없을 때도 일시 중지합니다. **Refresh and replan**을 선택하면 같은 자동 갱신 한도 안에서 모델이 미실행을 확인한 변경을 다시 계획할 수 있습니다. 새 변경안은 다시 승인해야 합니다.
- **Automatic refresh limit**: 자동 갱신을 허용할 때 실행당 횟수를 양의 정수로 지정합니다(기본 1회). 한도를 모두 사용한 뒤 다시 갱신이 필요하면 작업을 일시 중지하고 **Work process**에 사용 횟수와 한도를 표시합니다. **Resume**으로 한 번 갱신해도 자동 갱신 횟수는 차감되거나 초기화되지 않습니다. 자동 갱신과 수동 재개 모두 추가 모델 호출 비용이 발생할 수 있습니다.
- **Stop**: 추가 작업을 중단하고 이미 발생한 사용량과 기록을 보존합니다.

### 일시 중지와 재개, 모델 전환

**Pause after current step**은 진행 중인 모델 호출이나 도구 작업이 끝난 뒤 일시 중지합니다(**Pause requested** 동안에는 단계 경계까지 작업과 비용이 계속 누적되며, 최종 답변이 먼저 끝나면 정상 완료됩니다). **Paused** 상태가 되면 연결과 Workspace 점유를 해제하며, 저장된 일시 중지는 재시작 후에도 최대 24시간 유지되고 자동으로 유료 작업을 재개하지 않습니다.

- **대화 잠금과 재개**: 일시 중지 중에는 해당 대화의 메시지 전송, 편집, 재생성, 첨부, **Tools**, Workspace 문맥이 잠기며 다른 대화는 계속 이용할 수 있습니다. 입력 창 오른쪽 버튼은 **Resume**으로 바뀌고 확인 대화 상자를 거쳐 유료 작업을 이어갑니다(원래 질문을 검증할 수 없으면 비활성화). 새 요청을 시작하려면 **Discard run**으로 체크포인트를 폐기해 입력 창 잠금을 풀 수 있으며 초안은 유지됩니다.
- **재개 전 근거 확인**: 재개 전에 대화 분기, 연결, 메모리 권한, Workspace, 첨부를 확인합니다. 파일 수정으로 저장된 근거가 달라졌으면 현재 개요와 영향받은 범위를 다시 조회해 같은 실행의 새 구간으로 이어갈 수 있으며, 안전하게 갱신할 수 없으면 일시 중지 상태를 유지합니다. 재개 후에도 모델 호출 전과 최종 답변 저장 전에 근거를 다시 확인합니다.
- **모델 전환**: 일시 중지 중 **Conversation model**에서 다른 모델을 선택해 저장해도 체크포인트는 유지됩니다. 이 상태에서 **Resume**을 누르면 **Continue with a different model?** 확인 창이 열려 현재 모델, 대상 모델, 연결 호스트, 공유 문맥, 누적 비용을 안내하며 **Change model & resume**으로 확정합니다. 새 모델은 원래 질문, 완료된 모델 메시지, 저장된 도구 결과를 받되 이전 추론은 제외하고 미실행 도구 요청을 새로 판단하며, 대상 프로필의 메모리 권한, 입력 예산, 출력 제한, 요금을 적용합니다. 첫 전환 시도가 실패해도 기존 일시 중지 체크포인트는 보존되며 시도한 호출 비용은 기록될 수 있습니다.

### 작업 과정과 결과 보기

실제 도구 호출이 있는 실행은 모델 답변 또는 **App work result** 위에 **Work process**를 표시합니다.

- **실시간 진행과 타임라인**: 도구를 선택해도 첫 도구 호출 전까지는 일반 진행 상태(도구 호출 없이 끝나면 **Reasoning summary**만 표시)로 보이다가 첫 도구 호출 시 **Work process**로 전환됩니다. 긴 도구 호출 중에는 상단에 실시간 처리량(파일명 검색은 확인한 파일 수, 본문 검색과 파일 읽기는 처리한 바이트)을 표시하고 호출이 끝나면 사라집니다. 펼치면 호출별 공개 요약, 중간 출력, 도구 단계, 호출별 사용량과 호출별 **Details**를 페이지 단위로 조회합니다.
- **저장된 결과 조회**: **Open saved result**는 파일명이나 폴더, 요청 및 반환 범위, EOF나 남은 결과 유무를 먼저 보여 줍니다. 같은 리비전에서 연속된 읽기 조각은 하나의 본문으로 묶이며, 검색 결과는 일치 위치와 발췌 시작 위치를 구분하고 긴 목록은 키보드로 스크롤할 수 있는 영역에 표시합니다. **Result details**에서 정확한 리비전, 줄·열·바이트 위치, 누락 내역을, **Original result (JSON)**에서 저장 원문을 볼 수 있으며 현재 파일을 다시 읽거나 추가 결과를 자동 조회하지 않습니다.
- **저장된 변경안**: 실행에서 Workspace 변경안이 공개되면 **Review proposal**로 해당 리비전을 열 수 있습니다. diff는 변경 전후의 줄 번호, 추가·삭제한 내용, 각 줄의 줄 끝 문자를 표시합니다. 파일 경로에 마우스를 올리면 전체 경로를, 저장 시각에 올리면 시간대를 볼 수 있습니다. 읽기 전용 검토 화면을 열 때 대상 파일과 대화 분기가 일치하는지 확인합니다. 대상이 바뀌거나 검증할 수 없는 경우와 과거 변경안에서도 저장한 diff를 참고할 수 있습니다.
- **파일 변경 검토**: **Work process** 옆의 **Review changes**에서 변경 종류와 경로를 실행 순서대로 확인합니다. 생성·수정·삭제는 변경된 줄이나 빈 파일 여부를, 이름 변경은 원래 경로와 새 경로를 보여 줍니다. 창을 닫으면 승인 대기가 유지됩니다.
- **승인과 결과**: **Approve changes**는 목록 전체를 승인합니다. 검증을 통과한 변경을 차례로 Workspace에 적용하며 중간에 멈춰도 이미 적용한 변경은 남습니다. **Deny changes**는 목록 전체와 같은 모델 응답의 후속 동작을 건너뜁니다. 결정 후 **Work process**에서 각 파일 동작을 펼쳐 실제 결과를 확인합니다. **Open saved result**는 당시 보존된 검토 내용을 보여 줍니다. 결정 전에 묶음이 폐기되거나 만료되면 **No decision recorded**로 표시되며 검토 내용만 확인할 수 있습니다.
- **외부 변경 재검토**: 검토 창을 열 때 Workspace 변경이 확인되면 **Reassess changes**를 선택할 수 있습니다. 확인하면 기존 제안 전체와 같은 응답의 후속 작업을 건너뛰고 최신 정보를 바탕으로 모델에 다시 요청합니다. 추가 비용이 발생할 수 있습니다. 이미 적용된 변경은 유지하며 새 제안에는 별도 승인이 필요합니다. 창을 연 뒤 파일이 바뀌었다면 창을 닫고 다시 엽니다.
- **미채택 실행과 App work result**: 최종 답변 없이 끝난 시도는 검증된 원래 질문과 함께 독립된 행에 표시하며, 실패한 재생성은 이전 성공 답변 뒤에 표시하고 연결할 수 없는 오래된 기록은 **Other runs**에 모읍니다. 답변이 없는 시도는 **App work result**로 표시하며(모델 답변이나 대화 입력에 넣지 않음), 호출 수 제한, 시간·비용 목표, 비용 기록 누락, 입력 검사 차단, 취소(정리 완료까지 **Stopping** 표시), 앱 중단, 로컬 도구 시작·시간 초과 오류, Provider 오류를 구별합니다. 후속 동작으로 **Review limits & targets**와, 검증된 질문을 입력 창에 복사해 **Explore project**를 선택해 주는 **Prepare new request**(자동 전송 안 함)를 제공합니다.
- **하단 정보와 이력 보존**: 도구를 사용한 완료 답변과 **App work result**는 공통 하단 영역에 호출 수, 합산 토큰, 활성 실행 시간(일시 중지 시간 제외), 추정 비용, **Details**를 표시합니다(누락 사용량은 `0`으로 취급하지 않으며 사용량 표시 설정 적용). 대화를 다시 열면 이력과 페이지가 복원되며, 대화를 삭제해도 UI/API 열람만 닫히고 원본 실행 저장소와 별도 사용량 원장은 유지됩니다.

### Workspace 쓰기 복구

승인한 Workspace 편집은 디스크에 어떤 결과가 남았는지 확인하기 전에 중단될 수 있습니다. 예를 들어 원본을 옮긴 직후 앱이 종료되거나, Helios가 교체 파일을 놓기 전에 다른 프로그램이 같은 경로에 파일을 만들 수 있습니다. Helios는 앱을 시작할 때 미확정 쓰기를 다시 검사합니다.

결과가 미확정이거나 복구가 필요하면 **Work process**에서 해당 파일 동작을 펼치고 **Review recovery**를 선택합니다. Helios가 확인한 상태에 따라 가능한 동작을 표시합니다.

- **Recheck write**는 파일을 다시 검사해 기록된 결과를 갱신합니다.
- **Restore original**은 원래 경로가 비어 있을 때 검증된 원본을 되돌려 놓습니다. 다른 파일이 그 경로를 점유하고 있으면 두 파일을 모두 보존합니다.
- **Lift write restriction**을 선택하기 전에 표시된 경로를 모두 확인합니다. 이름 변경은 원래 경로와 새 경로를 함께 확인합니다. 해제하면 현재 상태를 유지하고 해당 경로에 다시 쓸 수 있습니다. 보관된 원본은 유지하며, 파일 생성 중 남은 임시 파일은 안내에 따라 검증 후 제거합니다.

적용이 확인된 편집을 되돌리는 기능은 별도로 제공할 예정입니다.

## 저장소

### 저장 공간 사용량

**Settings → Storage → Storage usage**에서 로컬 파일 크기를 확인합니다. **Settings**를 연 뒤 Storage 탭에 처음 들어가면 집계하며 **Refresh**로 직전 결과를 보면서 다시 집계할 수 있습니다. 막대는 전체 측정 용량 대비 비중을 뜻하며 부분 집계에서는 확인된 파일만 합계에 들어가고 **Not measured** 항목에는 비중을 표시하지 않습니다. 정리로 확보할 디스크 공간을 추정하지는 않으며 집계 범위는 [저장 공간 사용량](architecture.ko-kr.md#저장-공간-사용량)을 참고합니다.

### 저장소 정리

**Settings → Storage → Storage usage → Review cleanup**에서 **Cache**, **Settings & profile backups**, **Older conversations**(**App timezone** 날짜 기준 이전 대화), **Attachment copies** 중 하나를 선택합니다. 여러 페이지에서 최대 100개를 골라 **Remove selected**로 삭제하며(새로 고침이나 필터 변경 시 선택 해제, 보호 항목은 사유 표시), 첨부 사본을 삭제해도 원본 파일은 유지되고 대화를 삭제하면 저장된 메모리 요약도 함께 지워지지만 사용량 원장은 유지됩니다.

### 저장소 진단

**Settings → Storage → Storage diagnostics**에서 검사 방식을 선택합니다.

- **Run basic check**: 앱이 열린 상태에서 설정, 프로필, 대화, 개별 데이터베이스를 검사하며 **Stop check**로 중지할 수 있습니다.
- **Run deep check**: `python app.py`로 실행했을 때 사용할 수 있습니다. 확인 후 진행 중 요청을 마무리하고 잠시 종료해 첨부 내용과 저장소 간 참조까지 검사한 뒤 자동 재시작하며, 열린 브라우저 탭에서 결과를 이어서 볼 수 있습니다.

**Basic check**와 **Deep check**에는 상태와 **App timezone** 기준 최근 시각이 표시되며, 문제가 있는 행을 펼치면 세부 항목과 경로를 볼 수 있습니다. 저장된 보고서는 새로 고침이나 재시작 후에도 남습니다.

### 첨부 복구

저장소 검사에서 누락이나 손상이 확인되면(`python app.py` 실행 중) **Storage diagnostics**에서 **Attachment recovery**를 선택합니다.

1. **Browse**로 서버 컴퓨터의 백업 폴더를 고르거나 절대 경로를 입력한 뒤 **Preview recovery**를 선택합니다(같은 폴더의 재사용 가능한 미리 보기가 있으면 **Use saved preview**로 이어서 진행할 수 있습니다).
2. **Recovery preview**와 **Attachment details**에서 검증된 사본과 미해결 항목을 확인합니다(**Back**으로 폴더 변경, 필요 시 **Start a new preview**로 재검사).
3. 활성 저장소와 백업 폴더 바깥의 **Output folder**를 지정하고 **Create recovery copy** → **Create copy**로 확인하면 재시작 후 별도 사본에 복원을 적용하고 원래 저장소로 다시 열려 사본 경로와 **Verification details**를 표시합니다.

작업 중 모달을 닫아도 **View recovery progress**와 **View recovery result**로 다시 열 수 있습니다. Helios가 시작되지 않으면 [독립 실행 진단](architecture.ko-kr.md#독립-실행-진단)과 [오프라인 첨부 복구](architecture.ko-kr.md#오프라인-첨부-복구)를 참고합니다.

## 사용량과 비용

**Settings → Usage & costs**에서 기록된 토큰, 시간, 추정 비용을 확인합니다. 대화 화면 표시는 **Per-response usage**와 **Conversation usage footer** 토글(기본값 **On**)로 제어합니다. **Recorded usage**에서는 **Scope**(**This conversation**, **All conversations**), **Call type**(**All calls**, **Chat**, **Regeneration**, **Memory summaries**, **Legacy replies**), **Period**(**All recorded**, **Today**, **Last 7 days**, **Custom range**)로 걸러 **Token breakdown**, **Usage and coverage details**, **Daily totals**, **Call history**를 조회합니다. 사용량은 Provider 보고 토큰을 기준으로 누락과 `0`을 구분하며 추론 토큰을 출력에 중복 합산하지 않습니다.

요금은 **Settings → Connections → 프로필 → Token pricing**에서 100만 토큰당 USD 기준으로 표준, 캐시 읽기/쓰기, 긴 컨텍스트 요금과 **Threshold breakpoint**(기본 272,000토큰)를 설정합니다. 빈 표준 요금은 미설정(`0`은 무료), 빈 긴 컨텍스트 요금은 대응 표준 요금을 따르며 누락이나 오류는 입력란 아래에 표시합니다. 비용은 호출 시점 요금과 보고 사용량 기반의 추정치이므로 Azure 청구서나 계정 크레딧 조회가 아니며, 대화 삭제 후에도 독립 사용량 원장은 보존됩니다.

## 화면과 지역 설정

**Settings → General → Appearance & regional settings**에서 브라우저 화면 환경을 조정합니다.

- **Interface font**: **Default (Pretendard)**, **System font**, 컴퓨터의 **Installed font** 중 선택합니다(코드 블록은 고정 폭 글꼴 유지).
- **Text size**: **Small (90%)**, **Default (100%)**, **Large (110%)**, **Larger (125%)** 중 화면과 메시지 글자 배율을 선택합니다.
- **App timezone**: **Browser timezone** 또는 특정 시간대를 지정해 앱 전반의 타임스탬프, 일별 사용량 집계, 날짜 필터에 적용합니다.

**Theme**(**Dark**)와 **Interface language**(**English**)는 현재 고정되어 있습니다.
