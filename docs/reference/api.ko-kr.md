언어: [English](api.md) | ***한국어***

[README](../../README.ko-kr.md) · [사용 가이드](usage.ko-kr.md) · [아키텍처와 저장 형식](architecture.ko-kr.md) · ***API***

# API 참조

Helios `0.6.0-alpha`의 주요 백엔드 계약입니다. [README](../../README.ko-kr.md)에 따라 로컬 서버를 실행한 뒤 브라우저에서 FastAPI 자동 문서(`http://127.0.0.1:8000/docs`, `/docs`)를 열면 요청 본문과 전체 HTTP 라우트 스키마를 볼 수 있으며, 이 문서는 실행 수명 주기, 권한, 동시성 및 충돌 규칙을 다룹니다. 기본 서버에는 인증과 사용자별 권한 분리가 없습니다.

## API 지원 범위

| 항목 | 현재 구현 |
| --- | --- |
| 생성 API | 리소스 또는 프로젝트 기준 주소의 `/openai/v1/responses`. 일반 답변, 재생성, 메모리 요약에 사용합니다. |
| 인증 | 리소스 API 키. Microsoft Entra ID 인증은 아직 구현하지 않았습니다. |
| 클라이언트 | Foundry endpoint를 지정한 OpenAI Python SDK. `model`에는 Deployment 이름을 보냅니다. |
| 모델·입력 | 해당 API와 전송하는 입력 형식 및 지시문을 지원하는 Deployment가 대상입니다. |
| 다른 API | Chat Completions, Anthropic Messages 호출이나 자동 API 전환은 제공하지 않습니다. |

Microsoft Foundry에는 OpenAI 이외의 모델도 있습니다. Helios는 모델명으로 제조사, 용량, 지원 기능을 판별하지 않으며 Foundry의 모든 모델과 입력 조합에 대한 실제 호환성을 검증한 것도 아닙니다.

Microsoft의 [v1 API와 모델 지원 안내](https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle#model-support)는 Responses와 다른 v1 API의 지원을 구분하며, 리소스와 Deployment의 Responses 지원 및 입력 조건은 [Microsoft Responses 안내](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses)를 참고합니다. Provider 문서의 모델별 제한을 앱 전체의 공통 제한으로 적용하지는 않습니다.

## Endpoint 처리

프로필의 Endpoint는 리소스 루트 또는 Foundry 프로젝트의 API 기준 주소입니다. 인증 정보, 쿼리, 프래그먼트가 없는 `https://` URL과 인쇄 가능한 ASCII 문자로 구성된 비어 있지 않은 API 키를 사용합니다. 로컬 검증을 통과하지 못한 기존 프로필은 미설정으로 표시되며 계속 편집할 수 있고, 프로필 저장 요청의 검증 오류에는 제출한 값을 담지 않습니다.

Provider 요청은 환경 변수의 프록시 설정을 거치지 않고 검증한 주소로 직접 HTTPS 연결을 맺습니다. 확인된 주소 중 루프백, 링크-로컬, 미지정 또는 멀티캐스트 주소가 있으면 요청을 거절하며, TLS는 설정한 호스트 이름을 검증하고 클라이언트는 리다이렉트 응답을 오류로 처리합니다.

Provider 클라이언트는 앞뒤 공백과 끝의 `/`를 정리한 뒤 경로가 `/openai/v1`으로 끝나면 이를 유지하고 그렇지 않으면 `/openai/v1/`을 붙입니다. OpenAI SDK는 그 기준 주소 아래의 `responses`로 요청하며 프로젝트 Endpoint의 `/api/projects/<project-name>` 접두어를 유지합니다.

프로젝트 Endpoint의 조합 예시는 다음과 같습니다.

```text
Endpoint: https://your-resource.services.ai.azure.com/api/projects/your-project
SDK base: https://your-resource.services.ai.azure.com/api/projects/your-project/openai/v1/
POST:     https://your-resource.services.ai.azure.com/api/projects/your-project/openai/v1/responses
```

Microsoft의 [Foundry REST 참조](https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/aiproject)는 프로젝트 Endpoint와 `{endpoint}/openai/v1/responses` 경로를 명시합니다. 프로젝트 Endpoint를 일괄적으로 관리 전용 주소로 분류하지 않으며, 개별 `/responses` 주소나 쿼리 매개변수가 붙은 URL 대신 API 기준 주소를 입력해야 합니다. 실제 인증, 모델, 입력 지원 여부는 해당 Deployment에 따릅니다.

## 대화, 모델, 채팅 API

기본 상태 확인과 CRUD 라우트(`GET /api/health`, `/api/profiles/*`, `GET` / `POST /api/conversations`, `PATCH` / `DELETE /api/conversations/{conversation_id}`, `PATCH /api/conversations/{conversation_id}/messages/{message_index}`)의 요청·응답 스키마는 실행 중인 서버의 `/docs` 웹 페이지에서 확인할 수 있으며, 아래에서는 선택 상태, 스트리밍 옵션, 충돌 방지 규칙을 다룹니다.

### 대화 되돌리기 범위 검토

`POST /api/conversations/{conversation_id}/messages/{message_index}/rewind-review`는 선택한 사용자 메시지부터 마지막 턴까지 검토합니다. `expected_conversation_version`, `turn_id`(ID가 없는 이전 질문은 null), 저장된 그대로의 `created_at`, `content_sha256`(원문을 UTF-8로 인코딩한 뒤 계산한 소문자 SHA-256 해시)을 보냅니다. 대화가 없으면 HTTP `404`, 저장된 대화나 질문이 일치하지 않으면 HTTP `409`(`conversation_changed`), 작업 데이터베이스를 읽을 수 없으면 HTTP `503`(`rewind_review_unavailable`)을 반환합니다.

캐시하지 않는 응답에는 대화 버전 `version`, 질문 위치 `user_index`, 선택한 질문을 포함한 턴 수 `turn_count`, 검토 리비전 `revision`과 관련 실행 목록 `runs`가 포함됩니다. 각 실행에는 상태와 답변 채택 여부, 처리 순서에 따른 쓰기 목록이 표시됩니다. 각 쓰기는 상대 경로와 `effect`(`applied`, `reverted`, `unchanged`, `unknown`)를 제공합니다.

아직 되돌리지 않은 쓰기가 있으면 `file_state`는 `changes`, 없으면 `none`입니다. 근거가 불완전하면 `file_state`는 `unknown`입니다. `reasons`에서 기록 손상·누락(`unverified_history`), 턴 ID 누락(`unverified_turn`), 충돌 등으로 인한 쓰기·역변경 결과 미확정(`unresolved_write`)을 구분합니다. 이때 `paths`에는 일부 경로만 포함될 수 있습니다. 검토는 저장된 이력만 읽으며 현재 Workspace 파일 확인이나 되돌리기 예약·실행은 수행하지 않습니다.

### 파일 역변경 계획

`POST /api/conversations/{conversation_id}/messages/{message_index}/rewind-file-plan`에는 범위 검토 요청 필드와 검토 결과의 `revision`을 `expected_revision`으로 보냅니다. 대화나 질문이 바뀌면 HTTP `409`(`conversation_changed`), 파일 검사 전후에 검토 리비전이 일치하지 않으면 HTTP `409`(`rewind_review_changed`)를 반환합니다. 검사 중 연결 종료를 감지하면 작업을 취소하고 HTTP `499`를 반환합니다. 이 응답들은 캐시하지 않습니다.

- `state: ready`이면 `changes`에 현재 파일에서 최초 체크포인트로 돌아가는 경로별 차이를 담습니다. 각 항목에는 현재 경로 `path`, 복원 경로 `restore_path`, `operation`(`create`, `edit`, `delete`), 변경 줄과 줄바꿈 정보(`hunks`), 줄 수(`added_lines`, `removed_lines`), BOM 여부(`current_bom`, `restore_bom`)가 있습니다. 이름 변경은 두 경로의 차이로 표시합니다.
- `state: none`이면 남은 차이가 없습니다. `state: blocked`이면 `reasons`에 원인을 담고 부분 계획은 반환하지 않습니다. 두 경우 모두 `changes`는 빈 배열입니다.
- 파일을 검사해 산출한 `revision`은 파일 계획 전용입니다. 대화만 되돌릴 때는 범위 검토의 리비전을 사용합니다.

검증된 Helios 파일 변경만 검토합니다. 명령 실행이나 외부 시스템의 변경은 포함하지 않습니다. 파일을 예약하거나 변경하지 않습니다.

### 대화만 되돌리기

`POST /api/conversations/{conversation_id}/messages/{message_index}/rewind`에는 범위 검토 요청 필드와 함께 검토 결과의 `revision`을 `expected_revision`으로 보냅니다. 기존 초안을 교체할지 확인한 뒤 `replace_draft`를 `true`로 지정합니다. 서버는 선택한 질문부터 마지막 메시지까지 삭제하고 Workspace 파일은 그대로 둡니다. Provider를 호출하지 않습니다.

캐시하지 않는 응답에는 갱신된 `conversation`과 전송하지 않은 초안 `draft`가 포함됩니다. 초안에는 질문 원문 `content`, 검증된 `attachment_sources`, 사용할 수 없는 첨부의 원래 위치 `unavailable_indices`(0부터 시작)가 있습니다. 새 `draft_id`로 업로드 선택을 갱신합니다. 요청에 성공한 뒤에만 기존 초안을 교체합니다.

초안 교체 미동의(`draft_confirmation_required`), 검토 범위 변경(`rewind_review_changed`), 대화 변경, 첨부 검사 중 Workspace 변경(`attachment_workspace_changed`), 진행 중인 요청이나 일시 중지·승인 대기 등 작업 충돌에는 HTTP `409`를 반환합니다.

누락되거나 손상된 업로드는 초안에서 제외하고 원래 위치를 `unavailable_indices`에 표시합니다. 초안 준비나 대화 저장 중 저장소 오류가 발생하면 HTTP `503`(`rewind_unavailable`)을 반환합니다. 첨부 검사 중 서버가 연결 종료를 감지하면 되돌리기를 취소합니다(HTTP `499`). 두 오류 모두 대화를 그대로 유지합니다.

### 파일과 대화를 함께 되돌리기

파일도 복원하려면 같은 `rewind` 요청에 두 필드를 추가합니다. `expected_file_revision`에 `ready` 상태인 파일 계획의 `revision`을, `operation_id`에 새 UUID를 지정합니다. `expected_revision`에는 범위 검토 리비전을 그대로 사용합니다. 두 필드 중 하나만 보내면 HTTP `422`, 파일 계획이 바뀌면 HTTP `409`(`rewind_file_plan_changed`)를 반환합니다.

처음 성공한 응답에는 대화와 초안, 실행 기록 `rewind`가 포함됩니다. `steps`에는 각 역변경의 `id`, `operation`, `paths`, `status`가 실행 순서대로 기록됩니다. 파일 하나를 복원하는 데 여러 단계가 필요할 수 있습니다. 도중에 역변경이나 대화 저장이 실패하면 대화는 유지되며 이미 복원한 파일은 디스크에 남을 수 있습니다. 남은 변경을 검토하기 전에 실행 기록을 확인합니다.

같은 요청을 다시 보내면 파일 변경이나 초안 교체를 반복하지 않고 `rewind`만 반환합니다. `completed`이면 HTTP `200`, `running`, `saving`, `interrupted`이면 HTTP `409`입니다. 같은 대화에서 기록된 ID를 다른 요청에 사용하면 HTTP `409`(`rewind_key_reused`)를 반환합니다.

### 대화별 모델 선택

대화 JSON은 다음 응답에 사용할 `profile_id`와 독립적인 `profile_revision`을 저장하며, 자격 증명과 연결 설정은 공유 프로필 저장소에 보관합니다. 새 대화는 생성 시점의 활성 프로필을 초깃값으로 저장하므로 이후 활성 프로필을 바꿔도 기존 선택은 바뀌지 않으며, 모델 선택을 저장해도 본문 `version`, 메모리, Workspace, 메시지, 대화 정렬 시각은 유지됩니다.

대화 목록 및 상세 조회와 `GET /api/conversations/{conversation_id}/profile`은 `profile_id`, `profile_revision`, `profile_available`을 반환합니다. `PATCH /api/conversations/{conversation_id}/profile`에 `{"profile_id":"<profile ID>","expected_profile_revision":0}`을 보내 선택을 저장하면 값이 바뀔 때만 리비전이 증가하며, 오래된 리비전은 HTTP `409` (`conversation_profile_changed`), 없는 프로필은 HTTP `404`를 반환하고 저장 실패 시 이전 선택을 유지합니다.

기존 대화에서 `POST /api/chat`의 `profile_id`를 생략하면 저장된 선택을 사용하고, 명시하면 해당 요청과 이후 응답의 선택으로 저장하되 다른 대화나 전역 활성 프로필은 바꾸지 않습니다. 선택적인 `expected_profile_revision`은 다른 탭이 바꾼 모델로 전송하거나 오래된 선택을 덮어쓰는 일을 사전에 막습니다. 새 대화에 명시한 프로필은 최초 선택으로 저장되어(채택된 초안의 준비 실패 뒤 재시도에서도 유지) 대기 중이거나 실행 중이라 거절된 전송은 선택을 바꾸지 않습니다.

선택 필드가 없는 이전 대화는 목록, 상세, 선택 조회 또는 요청 시 마지막으로 확인 가능한 응답 프로필(도구 답변은 실행 메타데이터 참조, 없으면 현재 활성 프로필)로 한 번 초기화합니다. 삭제된 프로필은 ID를 유지한 채 `profile_available: false`를 반환하며, 선택이 없거나 사용할 수 없는 상태에서 보내면 다른 모델로 대체하지 않고 HTTP `409` (`conversation_profile_unavailable`)로 거절합니다.

진행 중이거나 일시 중지된 실행 중에도 다음 응답용 선택을 변경할 수 있으며, 이미 시작한 요청과 일회성 복구는 준비 당시 프로필을 유지합니다. 재개는 명시적으로 다른 모델을 지정해 인계하지 않는 한 현재 실행 구간의 모델을 유지하며, 인계 확인 전후로 선택을 다시 검사해 프로필 설정이 바뀌면 재확인을 요구합니다.

### 채팅 턴과 스트리밍 옵션

`POST /api/chat`은 새 질문을 보내거나 `regenerate_message_index`(동시 분기 편집을 막는 선택적 `expected_conversation_version` 포함)를 지정해 답변을 재생성합니다. `recovery_id`와 `operation_id`를 함께 전달하면 일회성 컨텍스트 복구 재시도를 요청하며, 선택적인 `context_preflight_mode`, `context_input_budget`, `context_input_budget_mode`로 해당 요청의 전송 전 입력 검사를 재정의할 수 있습니다.

저장된 사용자 메시지의 선택적 `turn_id`는 서버가 발급하는 UUID입니다. 메시지 편집 시 새로 발급하며, 답변 재생성 시 유지합니다. 이전 메시지에는 없을 수 있습니다. 요청의 `client_message_id`와 독립적입니다.

`POST /api/chat`이 SSE 스트림을 열면 `start`, `context_policy`, `context_warning`(경고 발생 시), `history_attachments`(이전 사본 복원 시), `memory_preparation`(`stream_preparation: true` 지정 시), `call_context`(`report_input_context: true` 지정 시), `delta`, `reasoning_summary`, `work_progress`, `work_output`, `work_usage`, `usage`, `paused`, `done`, `error` 이벤트를 보낼 수 있습니다.

## 컨텍스트 사용량 추정 API

### 초안 및 재개 입력 미리 보기

`POST /api/context/estimate`에는 `profile_id`, `workspace_revision`, `workspace_session_id`가 필요하며 저장된 대화는 `conversation_id`를 함께 보냅니다. 초안에는 `prompt`와 `attachment_sources`를 선택적으로 보내며(초안도 저장된 `work_tools`를 반영), 응답은 `estimated_input_tokens`, `declared_model_input_limit`, `scope`(`draft` 또는 `resume`)를 반환합니다. 미리 보기는 적용 가능한 저장 요약을 사용하고 Provider를 호출하지 않으며 `profile_id`가 없으면 HTTP `404`를 반환합니다.

일시 중지된 대화는 저장된 체크포인트와 요청한 프로필을 사용하며, `paused_run_id`로 특정 체크포인트를 지정할 수 있습니다. 미리 보기는 재개와 같은 Workspace 근거 및 명시적 입력을 검증해 체크포인트 ID 불일치나 근거 미확인 시 체크포인트를 유지한 채 HTTP `409`를 반환합니다.

같은 모델의 미리 보기는 현재 실행 구간의 저장 모델 출력과 완료한 도구 결과를 포함하며, `pending_tool_results: true`는 대기 중인 도구가 다음 호출에 입력을 추가할 수 있음을 뜻합니다. 모델을 바꾸면 첫 인계 호출의 입력을 추정하고 `pending_tool_results: false`를 반환합니다.

### 표시용 입력 한도 계산

`declared_model_input_limit`은 **Context usage** 비율의 분모이며, 두 한도를 모두 구할 수 있으면 더 작은 값을 사용합니다.

- `model_max_input_tokens`는 선언된 입력 한도를 제공합니다.
- `model_context_window`가 있고 출력 여유를 알 수 있으면 `max(0, 컨텍스트 창 크기 − 출력 여유)`를 제공합니다.

출력 여유는 `context_output_reserve`, `output_token_limit`, `declared_model_max_output_tokens` 중 설정된 최솟값입니다. 같은 모델로 재개할 때는 저장된 적용 출력 상한과 `declared_model_max_output_tokens`를 비교합니다.

구할 수 있는 값이 하나면 그 값을 반환하고 둘 다 없거나 컨텍스트 창 크기만 있으면 `null`을 반환합니다. 한도가 `0`이면 입력 공간이 없음을 뜻합니다. Settings와 전송 전 검사도 같은 선언 한도를 사용하며, 전송 허용은 보존된 레거시 한도를 포함한 입력 예산에, 메모리 계획은 요약 전용 출력 여유 정책에 따릅니다.

### 실행 중 입력 추정치 받기

`POST /api/chat`이나 `POST /api/work-runs/{run_id}/resume`에 `report_input_context: true`를 보내면 호출별 `call_context` 이벤트(`call_id`, 추정 실패 시 `null`인 `estimated_input_tokens`, `declared_model_input_limit`)를 받을 수 있으며, 같은 `call_id`의 `usage` 또는 `work_usage` 이벤트에서 보고된 `usage.input_tokens`와 대조할 수 있습니다. Work tools 후속 호출마다 별도의 호출 ID와 추정치를 보내며 이 옵션은 보고 여부만 제어합니다.

## 메모리 정책 API

`POST /api/chat`에 `stream_preparation: true`를 보내면 스트림에서 준비 이벤트를 받습니다. 응답 전 요약을 제출하면 `phase: "summary_started"`인 `memory_preparation`을, 이전 메시지가 있으면 `start.memory_source`로 `original_history`, `saved_summary`, `new_summary` 중 선택된 입력을 알리며, 이후 원문으로 폴백하면 `phase: "ready"`와 갱신된 `source`를 보냅니다. 스트림을 연 뒤 준비 중 오류가 나면 `error` 이벤트에 `preparation_status`와 `detail`을 담아 보내며 옵션을 생략하면 HTTP 오류를 반환합니다.

동일 출처의 `WS /api/conversations/{conversation_id}/memory/updates`는 연결 직후와 변경 시 `phase`를 전송합니다. 첫 백그라운드 요약 시작 시 `updating`, 저장 시 `updated`, 미저장 종료 시 `not_updated`를 보내며 종료 상태는 4.5초 뒤 `idle`로 돌아갑니다.

`GET /api/context-policy`는 선택적 `profile_id`의 적용 정책을 반환하고, `POST /api/context-policy/preview`는 프로필 수정과 같은 필드를 받아(생략 시 `profile_id` 값 또는 새 프로필 기본값 사용) 저장된 앱 설정 기준의 입력·출력 한도 출처와 요약 생성 준비 상태를 설정 변경 없이 반환합니다.

`GET /api/settings`는 앱 설정과 기본값을 반환하고, `PUT /api/settings`는 엄격한 불리언 `memory_generation_enabled`, `memory_use_saved_summaries`, `memory_background_enabled`를 받습니다(`null`은 기본값 복원). 이 설정만으로 프로필의 **Conversation memory** 권한을 켜지 않으며, 원문 모드는 저장된 요약을 유지한 채 미사용 요약을 자동 생성하지 않습니다.

- **세부 정책 플래그 (`summary_policy.state`)**: 실제 적용되는 `use_saved_summaries`, `generation_enabled`, `background_enabled`는 독립 불리언이며 저장 요약 사용에는 새 생성용 용량 정보가 필요하지 않습니다. 백그라운드 변경은 백그라운드 작업만, 생성 변경은 새 요약 작업만 멈추고, 저장 요약 사용 변경은 미전송 메모리 입력과 이후 도구 동작 권한을 철회합니다. 저장에 성공해야 새 정책을 공개합니다.
- **레거시 `summary_trigger_tokens: 0` 호환**: 새 컨트롤 없이 임곗값을 `0`으로 바꾸면 생성과 저장 요약 사용을 끄고, `0`에서 자동 또는 양수로 바꾸면 이전 활성 상태를 복원합니다. 컨트롤을 명시하면 `0`으로 생성을 멈춘 채 저장 요약을 켤 수 있으며, 임곗값 없이 생성을 명시적으로 켜면 `0`이 Automatic으로 바뀝니다. `0`을 이행할 때는 새 호출 없이 둘 다 끕니다.
- **권한 유지**: 준비된 작업은 생성이나 백그라운드 변경 시 입력을 유지하지만, 메모리를 사용한 재개와 인계에는 현재 앱 정책과 관련 프로필의 저장 메모리 사용 권한이 모두 필요합니다. 일회성 컨텍스트 복구는 해당 재시도만 허용하며 자동 백그라운드 요약을 예약하지 않습니다.

## 토큰 추정 어휘 파일 API

`GET /api/settings/tokenizer`는 네트워크 접속 없이 로컬 파일을 확인해 `state`(`ready`, `missing`, `invalid`, `installing`)와 `can_install`을 반환합니다. 설치하려면 루프백에서 `localhost`, `127.0.0.1` 또는 `::1`에 `X-Helios-Tokenizer: install` 헤더를 붙여 본문 없이 `POST /api/settings/tokenizer`를 보냅니다.

설치 완료 시 HTTP `200` (`state: "ready"`), 이미 다운로드 중이면 HTTP `202` (`state: "installing"`)를 반환합니다. 접근 실패는 HTTP `403`, 캐시 쓰기 잠금이나 삭제 경합은 HTTP `409`, 다운로드·검증 실패는 HTTP `502`, 로컬 저장·로드 실패는 HTTP `500`을 반환합니다. `installing` 상태에서는 `download` (`phase`: `downloading` 또는 `verifying`, `received_bytes`, `total_bytes`)를 포함하며 실패 시 다음 시도, 삭제 또는 재시작 전까지 `installation_error`를 유지합니다.

어휘 파일이 없으면 `estimation_method: "script_aware_heuristic_with_approximate_framing"`을 반환하며, 텍스트 기준은 `o200k_base`를 참조하고 `estimate_is_exact`와 `estimate_is_model_specific`은 `false`입니다. 어휘 파일 삭제는 [토크나이저 어휘 파일 삭제](#토크나이저-어휘-파일-삭제)를 참고합니다.

## 기록된 사용량 API

`GET /api/usage`와 `GET /api/usage/calls`는 로컬 호출 원장을 조회하며, 선택적인 `conversation_id`, `kind`(`chat`, `regeneration`, `summary`, `legacy_reply`), `start_date`, `end_date` 필터를 지원합니다(잘못된 `timezone`이나 범위는 HTTP `400`). 날짜 필터는 시작일과 종료일을 모두 포함해 지정한 IANA `timezone`(기본 `UTC`) 기준으로 계산하며, 시작 시각을 알 수 없는 호출은 날짜 필터 지정 시 제외합니다.

### 사용량 집계 조회

`GET /api/usage`는 `totals`, 현지 날짜별 `by_date`, 선택한 대화 또는 전체 원장의 불투명 `revision`을 반환합니다. 알 수 없는 사용량, 누락된 비용, 불완전한 과거 기록 범위는 별도 필드로 구분하며 비용은 저장 단가와 보고된 사용량으로 추정합니다.

### 호출 기록 조회

`GET /api/usage/calls`는 단일 읽기 스냅숏에서 최신순 `calls`와 필터링된 `total`을 반환합니다(`limit` 기본 `100`, 범위 `1`–`200`; `offset` 기본 `0`, 범위 초과 시 빈 목록과 전체 건수 반환).

메모리 요약 호출은 입력 추정치를 `input_context.estimated_input_tokens`에, 보고된 Provider 입력 토큰을 `usage.input_tokens`에 기록하며 응답 전, 백그라운드, 일회성 복구 요약 모두 구간 및 재시도마다 고유 ID를 부여합니다(로컬 계산 실패 시 `null`로 진행). `input_context.declared_model_input_limit`은 [표시용 입력 한도 계산식](#표시용-입력-한도-계산)을 따르고 `memory_output_headroom`은 요약 계획에만 적용되므로 컨텍스트 창이 있어도 해당 필드는 `null`일 수 있습니다.

### 사용량 변경 알림 구독

동일 출처의 `WS /api/usage/changes`에 `GET /api/usage`에서 받은 `revision`과 선택적 `conversation_id`를 전달하면 오래된 경우 연결 직후 현재 리비전을 보내고, 이후 사용량이 바뀔 때마다 `{"revision":"…"}`을 전송해 재조회를 알립니다.

### 요약 호출 사용량 조회

`GET /api/usage/summaries`는 별도 요약 호출 저장소를 조회합니다(`conversation_id` 필터 지원). 다른 호출과 요약 호출을 합쳐 보려면 중복 합산을 피하도록 `GET /api/usage`만 사용합니다.

## Workspace API

### 범위와 폴더 선택

`POST /api/workspace`는 폴더 없는 초안을 만들고, `GET /api/workspace`는 상태(`conversation_id` 또는 `workspace_session_id` 전달, `include_entries=false`로 목록 생략)와 함께 `read_policy_status`, `session_id`, `revision`을 반환합니다. 호출자는 이를 `workspace_session_id`, `workspace_revision`으로 폴더 변경, 미리 보기, 채팅, [Workspace 첨부 검사](#파일-선택과-검사)에 전달하며(저장된 대화는 `conversation_id` 포함), 첫 채팅 시 초안의 연결이 대화에 저장되고 식별자가 없는 레거시 요청은 임시 Workspace를 사용합니다. `GET /api/conversations/{conversation_id}`에는 `workspace_available`도 포함됩니다.

`POST /api/workspace/path-check`에 `{"path":"<폴더 절대 경로>"}`를 보내 폴더 유효성을 검사할 수 있습니다(유효 시 HTTP `204`, 오류 시 HTTP `400`). 네이티브 선택은 클라이언트 UUID를 사용한 동일 출처 `WS /api/workspace/picker/{token}`으로 `start`(선택적 `conversation_id` 또는 `workspace_session_id`), `resume`, `cancel`을 보내며 선택 시 `status: "selected"`와 `path`를 반환합니다.

진행 중인 Workspace 작업이 끝나면 `PUT /api/workspace/root`에 범위 필드와 절대 경로 `path`(연결 해제 시 `"path": null`)를 보냅니다. 숨김 경로의 제외 여부를 바꾸려면 `read_options.ignore_hidden`을 전달합니다. `read_policy_status.custom`은 루트의 `.heliosignore` 상태를 나타냅니다.

### 문맥과 파일 미리 보기

다음 로컬 미리 보기 API는 현재 Workspace 범위 필드를 받으며 모델이나 MCP 프로세스를 호출하지 않습니다.

| 요청 | 결과 |
| --- | --- |
| `POST /api/workspace/context` | 바로 아래 항목의 제한된 개요를 `context`, `revision`, `session_id`로 반환합니다. |
| `POST /api/workspace/structure` | `path`, `max_depth`, `max_entries`, `include_absolute_path`로 지정한 구조를 `context`, `root`, `revision`, `session_id`로 반환합니다. |
| `POST /api/read-file` | `/` 구분 상대 경로 `path`의 `path`와 UTF-8 `content`를 제외 규칙, 보호 경로, `attachment_max_text_bytes` 한도 내에서 반환합니다. |

파일 미리 보기는 제외·보호 경로, 잘못된 UTF-8, 크기 초과 시 HTTP `400`, 권한 거부 시 HTTP `403`, 파일 부재 시 HTTP `404`를 반환합니다. Workspace 연결 시 채팅에는 제한된 개요가 자동 포함되며 `POST /api/chat`의 `workspace_structure`로 구조를 추가할 수 있습니다(`workspace_structure: null`이어도 자동 개요는 유지).

## 독립 첨부 API

### 파일 선택과 검사

네이티브 선택은 `WS /api/attachments/picker/{token}`을 사용하며(현재 대화 또는 Workspace 초안 폴더에서 시작), 브라우저가 보낸 임의 서버 경로를 읽지 않고 앱 선택 창에서 고른 파일만 검사·저장 경로로 넘깁니다.

백엔드 API 클라이언트는 `POST /api/attachments/uploads?filename=notes.txt` 본문에 원본 바이트를 보내 HTTP `201`과 앱 발급 UUID, `reference`, `inspection` 메타데이터를 받을 수 있습니다(표시 파일명만 허용하며 크기 초과 시 HTTP `413` (`attachment_too_large`)을 반환하고 실패·취소 업로드를 정리). 반환된 참조는 `POST /api/attachments/inspect`와 `POST /api/chat`의 `attachment_sources`에 전달합니다.

```json
{"attachment_sources":[{"source":"upload","attachment_id":"<app-issued UUID>"}]}
```

Workspace 참조는 `{"source":"workspace","path":"notes.txt"}`이며 검사 시 해당 Workspace의 리비전과 세션 ID를 함께 반환하고 범위가 바뀌면 HTTP `409` (`attachment_workspace_changed`)로 거절합니다. 기존 `paths` 검사 및 채팅 `attachment_files`, `workspace_file`, `workspace_files` 필드도 Workspace 선택 시 지원하며, 개별 파일 오류에는 0부터 시작하는 `detail.source_index`가 포함될 수 있습니다.

### 업로드 사본 관리

`GET /api/attachments/uploads`는 보존 중인 사본과 가용 상태를, `GET /api/attachments/uploads/{attachment_id}`는 가용 사본의 메타데이터를 반환합니다.

`PUT /api/attachments/drafts/{draft_id}`에 `{"attachment_ids":["<업로드 UUID>"]}`를 보내 24시간 이내에 초안 참조를 유지할 수 있습니다(`[]`은 해제, 선택적 `released_attachment_ids`는 서버 등록이 완료되지 않았던 제거 사본을 다른 소유자 참조를 보호하며 해제). 미참조 새 업로드는 정리 전 24시간 유예를 받으며 초안 응답은 실제 파일 삭제 전에 저장된 해제 상태를 확정합니다. `{"attachment_ids":[],"close":true}`는 멱등하게 초안을 닫으며 이후 24시간 동안 같은 ID 갱신에는 HTTP `409` (`attachment_draft_closed`)를 반환합니다.

`DELETE /api/attachments/uploads/{attachment_id}`는 참조 없는 사본만 삭제하며, 대화, 초안, 실행 중 요청, 유효한 재시도 영수증이 참조하면 HTTP `409`를, 없거나 삭제된 ID 조회는 HTTP `410`을 반환합니다.

### 채팅에서 첨부 사용

채팅은 사용자 메시지에 명시된 참조를 저장합니다. 재생성에서 `attachment_sources`를 생략하면 대상 메시지의 참조를 복원하고, `[]`를 보내면 성공 시 교체 답변과 함께 원자적으로 비웁니다(레거시 경로 필드는 현재 요청 선택을 유지하며 일회성 복구는 실패 요청의 사본을 유지하되 사본 삭제 시 복구 영수증을 폐기). 이미지·PDF 바이트와 추출 본문은 대화 JSON에 복사하지 않습니다.

답변 준비는 메모리를 적용한 뒤 요약되지 않은 원본 이력의 업로드 텍스트 첨부를 원래 사용자 입력으로 복원할 수 있습니다(네이티브 미디어와 레거시 Workspace 참조 제외, 현재 턴 선택 우선, 중복 ID는 가장 최근 유지 턴에 한 번만 포함). 스트림의 `history_attachments` 이벤트는 `included`, `limited`, `unavailable` 건수를 알리며 새 메시지의 저장 참조는 바꾸지 않습니다. `GET /api/conversations/{conversation_id}`는 업로드 ID 키 기준의 `attachment_files` (`filename`, `size_bytes`, `available`; 읽기 불가 시 앞의 두 필드는 `null`)를 반환하며, 새 `POST /api/chat` 턴은 스트림 유실 후 턴을 식별하기 위한 `client_message_id` UUID를 보낼 수 있습니다(중복 전송 방지는 아님).

### Office 첨부 추출

`POST /api/attachments/inspect`는 `files[].warnings`에 파일별 경고를 반환하며, 채팅도 새 첨부와 이력 복원 사본에 같은 추출 방식을 사용합니다.

- **DOCX**: 본문 순서, 제목 계층, 정규화된 중첩 목록, `R2C3` 형식의 셀 위치(병합 셀은 한 번만 표시), 구역별 머리글·바닥글을 보존합니다.
- **XLSX**: 시트명과 셀 주소, 수식과 `saved_value` 또는 `saved_error`(누락 시 `null`, 빈 문자열 유지), 배열·데이터 표 기준 셀 범위, 누락 값과 저장 오류 개수를 반환합니다.
- **PPTX**: 슬라이드별 이미지 대체 텍스트, 일반 차트 계열(0 기반 인덱스와 X, Y, 버블 크기 분리), 발표자 노트를 추출하고 누락·미지원 차트 데이터를 안내합니다.

## Work tools 및 실행 API

[Workspace API](#workspace-api)로 폴더를 선택한 뒤 `POST /api/chat`에 현재 Workspace 범위와 함께 읽기 전용은 `work_tools: ["explore_project"]`, 조회와 승인 기반 변경은 `work_tools: ["edit_project_files"]`를 보냅니다.

### 대화별 도구 선택

Workspace와 대화 상세 응답은 `work_tools` (`enabled` 배열과 독립 `revision`)와 `effective_work_tools` (`id`, `scope`, `required_by` 목록)를 반환하며, 새 초안과 이전 대화는 빈 배열로 시작합니다. `PUT /api/work-tools/selection` (`workspace_revision`, `workspace_session_id`, `enabled`, `expected_revision`, 저장 대화의 `conversation_id`, 응답에 `effective`를 포함하는 선택적 `include_effective: true`)으로 저장합니다. 두 도구 모두 사용 가능한 Workspace가 필요합니다. 편집을 꺼도 탐색을 유지하려면 두 ID를 함께 저장합니다. 저장해도 대화 `version`이나 정렬 시각은 바뀌지 않고 폴더나 **Automatic reading** 옵션을 바꾸면 저장된 선택이 초기화됩니다.

`POST /api/chat`에서는 `work_tools`와 `expected_work_tools_revision`을 함께 보냅니다(기대 리비전 생략 시 해당 요청에만 적용, 레거시 `explore_project` 불리언도 일치하면 허용). 오래된 선택은 HTTP `409` (`work_tools_changed`)와 현재 `detail.work_tools`, `detail.effective_work_tools`를 반환하며 해석할 수 없는 선택은 HTTP `422` (`invalid_work_tools`)를 반환합니다. 순서는 무관하고 중복 ID는 거절하며 사용할 수 없게 된 저장 선택은 빈 `effective_work_tools` 배열로 반환합니다. 수락된 실행의 `start` 이벤트에는 `work_tool_scope`가 포함됩니다.

```json
{"prompt":"이 프로젝트의 설정 로딩을 설명해 주세요.","work_tools":["explore_project"],"workspace_revision":1,"workspace_session_id":"<current session>","exploration_limits":null}
```

### 진행, 사용량, 취소

SSE의 `start`와 `done`은 `run_id`, `work_progress`는 단계와 도구 호출 ID, `work_usage`는 호출별 사용량, `run_usage`는 별도 집계를 전달합니다. 최종 `done`과 `GET /api/conversations/{conversation_id}`의 도구 답변은 실행·사용량 저장소에서 계산한 표시용 `response_metadata`를 포함하며(메시지 필드나 사용량 원장에 중복 기록 안 함), 오류 시에도 실행 참조와 알려진 합계를 반환합니다(저장소 불가 시 `unknown`). 연결, 가격, 정책, 읽기 범위는 시작 시 고정되며 대화 변경·삭제, Workspace 변경, 이미 사용한 메모리 철회는 후속 동작을 중지합니다(첫 제출 전 메모리 철회는 원문 재구성 가능). 전체 원장 합계는 [기록된 사용량 API](#기록된-사용량-api)를 참고합니다.

긴 검색과 읽기에서는 활성 `run_id`, `segment_id`, `response_id`, `call_id`에 `phase: "tool_progress"`인 `work_progress`를 보낼 수 있으며, `progress`는 증가하는 양수 `processed`와 `unit`(`files` 또는 `bytes`)을 스트림 전용으로 전달합니다. 실행 이력과 활동 API의 추가 `failure` 필드는 정제된 진단 메타데이터(`code`, 분류, 단계, 응답 상태, HTTP 상태, 요청 ID, 재시도 대기)만 저장합니다. 로컬 MCP 세션 장애로 실행이 끝나면 SSE `error` 코드가 실행의 `reason`에 저장됩니다.

| 사유 코드 | 원인 |
| --- | --- |
| `mcp_startup_failed` | 로컬 도구 서버가 초기화에 실패했거나 도구 확인 전에 연결이 끊겼습니다. |
| `mcp_startup_timeout` | 로컬 도구 서버 시작 시간이 초과되었습니다. |
| `mcp_tool_timeout` | 개별 로컬 도구 호출 시간이 초과되었습니다. |
| `mcp_tool_contract_changed` | 도구 계약이 기대한 명세와 일치하지 않습니다. |
| `mcp_server_exited` | 준비된 로컬 도구 서버가 예기치 않게 종료되었습니다. |
| `project_tool_unavailable` | 그 밖의 로컬 도구 세션 장애가 발생했습니다. |

요청 취소나 연결 종료 시 로컬 도구 정리가 끝날 때까지 Workspace 점유를 유지합니다. 재생성은 새 실행을 만들며 성공한 최종 답변과 첨부 참조 갱신 시에만 기존 분기를 교체하고 실패·취소 시 보존합니다. 종료 상태 저장조차 실패하면 점유를 해제하고 저장 상태를 `unavailable`로 표시하며 재시작 시 미완료 실행을 `interrupted`로 복구합니다. 탐색의 컨텍스트 오류에는 일회성 요약 영수증을 발급하지 않으며 대화 저장 실패로 남은 미채택 `completed` 실행은 자동 채택하지 않습니다.

### 일시 중지, 재개, 중지

| 엔드포인트 | 요청 조건 | 동작 |
| --- | --- | --- |
| `POST /api/work-runs/{run_id}/pause` | `conversation_id`, `work_control_id` | 안전한 단계 경계에서 일시 중지를 요청합니다(정리 후 `paused`, 먼저 완료되면 `done`). 안전한 체크포인트가 없으면 HTTP `409` (`pause_unavailable`)를 반환합니다. |
| `POST /api/work-runs/{run_id}/resume` | `conversation_id`, `expected_conversation_version`, `expected_checkpoint_revision`, `expected_execution_revision` | 화면에 표시된 체크포인트와 대화 요청 슬롯을 점유한 뒤 같은 `run_id`를 SSE로 이어갑니다. 체크포인트가 바뀌었거나 일시 중지 상태가 아니면 HTTP `409`를 반환합니다. |
| `POST /api/work-runs/{run_id}/stop` | `conversation_id`와 아래에서 설명하는 스트림 ID 또는 저장 상태의 리비전 | 일치하는 활성 또는 대기 상태 실행에 `cancelled` (`user_stopped`)를 기록합니다. 완료된 결과는 보존합니다. |

스트림을 제어할 때는 작업 SSE의 `start` 이벤트에서 받은 `work_control_id`를 보냅니다. 같은 스트림에서 근거가 자동으로 갱신되어도 이 ID는 유효합니다. 스트림이 막 일시 중지나 승인 대기를 저장했다면 이 ID로 실행을 중지할 수 있습니다. 재개나 승인 결정으로 실행을 이어갈 때는 새 ID를 발급합니다. 저장된 실행을 폐기할 때는 `expected_conversation_version`과 `expected_execution_revision`에 더해 일시 중지에는 `expected_checkpoint_revision`, 승인 대기에는 `expected_approval_revision`을 보냅니다. 화면에 표시된 실행이나 저장 상태가 이미 바뀌었으면 일시 중지·중지 요청에 HTTP `409` (`work_control_changed`)를 반환합니다.

대기 중인 실행이 있는 대화에서 새 전송, 재생성, 메시지 편집은 체크포인트를 보존한 채 HTTP `409` (`work_run_paused` 또는 `work_run_waiting_approval`)로 거절합니다. 대화와 실행 이력 응답은 페이지네이션과 무관하게 일시 중지한 실행을 `paused_run`으로, 대기 중인 읽기 승인을 `approval_run`으로 반환합니다.

요청을 준비하거나 스트리밍하거나 정리하는 동안에는 해당 대화의 메시지 편집과 대화 삭제에 HTTP `409` (`conversation_request_in_progress`)를 반환합니다. 메시지 편집에 `expected_conversation_version`을 보내면 편집 전에 저장된 분기가 바뀌었을 때 HTTP `409` (`conversation_changed`)를 반환합니다.

미완료 작업을 검증할 수 없으면 대화 응답은 원문을 제공하고 `work_context_unavailable: true`를 반환하며 `paused_run`과 `approval_run`은 비웁니다. 종료 상태로 기록되어 있어도 비공개 재개 입력이 남아 있으면 같은 제한을 적용합니다. 저장된 작업을 복구하기 전에는 분기 변경과 작업 재개 요청에 HTTP `409` (`work_context_unavailable`)를 반환합니다.

- **권한과 범위별 근거 검사**: 일시 중지는 권한과 명시적 Workspace 파일을 먼저 확인하고(실패 시 `authority_changed`), 재개 전에는 폴더 식별자와 제외 규칙을 제한된 메타데이터 목록과 별도로 검증하며 명시적 Workspace 파일과 업로드를 SHA-256으로 확인하고 기존 조회 범위 안에서 관찰 결과를 재검사합니다(범위 기록이 없는 구 체크포인트는 전체 목록 일치 필요). 체크포인트가 있는 Explore는 실행 중 매 모델 호출 전과 최종 답변 채택 전에도 다시 검사합니다.
- **Workspace 변경 대응**: `POST /api/chat`으로 Workspace 도구를 요청할 때 `workspace_change_policy`를 지정할 수 있습니다. `refresh_evidence`(기본값)는 읽기를 자동 승인하면 오래된 근거를 갱신합니다. `pause_for_review`는 일시 중지합니다. 두 방식 모두 승인한 변경을 시작할 수 없으면 일시 중지합니다. `refresh_and_replan`은 미실행을 확인한 변경의 자동 재계획도 허용하며 `edit_project_files`가 필요합니다(미지원 시 HTTP `422`). 승인이 필요한 읽기는 자동으로 반복하지 않습니다. 실행 메타데이터에 선택한 정책을 포함합니다.
- **갱신 정책**: `POST /api/chat`으로 Workspace 도구를 요청할 때 `exploration_limits.automatic_refresh_limit`을 양의 정수로 지정할 수 있습니다. 실행 메타데이터의 `goals.automatic_refresh_limit`(기본값 `1`)과 `automatic_refresh_count`는 한도와 사용 횟수입니다. 확정한 자동 갱신만 집계합니다. 재개, 명시적 재검토, 모델 인계는 횟수를 차감하거나 초기화하지 않습니다.
- **입력 갱신**: 새 `refresh` 구간에서 현재 개요와 자동 읽기가 허용된 기존 조회 범위의 첫 페이지를 준비합니다. 교체한 구간의 출력, 추론, 결과, 커서는 제외합니다. 미리 보기와 재개 `start`에는 `workspace_refreshed: true`, 실행 중 `work_progress`에는 `phase: "workspace_refreshed"`와 갱신된 `automatic_refresh_count`를 보냅니다.
- **갱신 체크포인트**: 검토가 필요하면 `run.pause_reason`을 `workspace_changed`로, 다음 자동 갱신이 한도를 초과하면 `refresh_limit`으로 지정해 안전한 지점에서 `paused` 이벤트를 보냅니다. 파일이 원래 상태로 돌아와도 미리 보기, 재개, 모델 인계 시 입력을 새로 구성합니다. 이전 최종 답변 후보는 채택하지 않습니다.
- **근거 충돌과 권한 오류**: 접근 불가 누락(`inaccessible_entry`, `inaccessible_file`) 등으로 검증을 마칠 수 없거나 저장 입력을 사용할 수 없으면(`evidence_issue: "saved_input_unavailable"`) 체크포인트를 보존한 채 HTTP `409` (`resume_evidence_changed`)를 반환합니다. 갱신 입력이 차단 예산을 넘으면 `detail.assessment`와 함께 HTTP `413` (`resume_refresh_input_blocked`)을 반환하며 체크포인트를 유지합니다. 제외 규칙 변경 등 검증된 권한 불일치는 HTTP `409` (`resume_context_changed`)를 반환하고 일시 중지 실행을 종료합니다.

### 읽기 승인

`POST /api/chat`은 두 Workspace 도구 중 하나 이상을 선택한 요청에 `project_read_approval: "ask"`를 받습니다. 이 정책은 새 실행에 적용됩니다. 기본값 `"automatic"`은 허용된 읽기를 즉시 실행합니다. Workspace 체크포인트를 검증할 수 없으면 스트리밍 전에 HTTP `409` (`approval_unavailable`)를 반환하며, 스트리밍으로 준비 상황을 보내는 중에는 SSE 오류를 보냅니다.

승인이 필요한 읽기에 도달하면 Workspace 점유를 해제하고 로컬 도구 세션을 닫은 뒤 SSE를 `approval_required`로 종료합니다. 이 이벤트에는 `run_id`, `segment_id`, 대화 및 실행 이력 API의 `approval_run`과 같은 실행 데이터가 포함됩니다. 실행 데이터에는 대기 중인 승인 리비전, `approval_expires_at`, 등록된 함수 이름과 인자를 담은 `action`이 들어 있습니다.

`POST /api/work-runs/{run_id}/approval`은 `conversation_id`, `expected_conversation_version`, `expected_approval_revision`, `decision`을 받습니다. `decision`은 `"approve"` 또는 `"deny"`이며, 같은 실행 구간을 새 SSE 스트림으로 이어갑니다. 승인한 읽기는 한 번만 실행권을 받습니다. 거절하면 완료한 결과를 보존하고, 해당 호출에는 `approval_denied`, 같은 응답의 후속 호출에는 `skipped_after_denial`을 기록합니다. 거절을 기록한 뒤 로컬 근거를 검사합니다. 근거가 달라졌으면 Provider 호출 없이 `resume_evidence_changed`로 중지합니다. 계속 진행하다 다음 승인이 필요하면 `approval_required`로 스트림을 종료합니다.

읽기 승인을 요청한 실행은 메타데이터의 `has_approval_activity`를 통해 확인할 수 있습니다. 거절하거나 건너뛴 단계는 작업 기록의 `approval_outcome`에 `"approval_denied"` 또는 `"skipped_after_denial"`을 반환합니다.

오래됐거나 이미 접수됐거나 만료된 결정은 HTTP `409` (`approval_conflict`)를 반환합니다. 스트림을 연 뒤 결정을 접수하기 전에 대기 상태가 달라지면 같은 코드를 SSE 오류로 보냅니다. Workspace 메타데이터가 달라졌고 이전 근거를 여전히 검증할 수 있으면 승인 요청은 HTTP `409` (`approval_action_changed`)와 새 `detail.approval_run`을 반환하며, 원래 만료 기한을 유지합니다. 실행 직전에 변경을 발견하면 SSE `approval_action_changed` 오류를 보냅니다.

다음 검증 오류는 동일한 승인이 계속 대기 중일 때 `waiting_approval` 상태와 만료 기한을 보존합니다.

| 응답 | 원인 |
| --- | --- |
| HTTP `409` (`approval_context_changed`) | 대화, Workspace 권한 또는 명시적으로 선택한 Workspace 파일이 바뀌었습니다. 모델 연결을 사용할 수 없거나 설정이 바뀐 경우와 현재 메모리 정책이 저장 입력을 허용하지 않는 경우도 포함합니다. |
| HTTP `409` (`resume_evidence_changed`) | 이전 Workspace 근거가 바뀌었거나 검증할 수 없습니다. |
| HTTP `410` (`attachment_source_missing` 또는 `attachment_source_damaged`) | 필요한 업로드 원본이 없거나 손상되었습니다. |

탐색 한도에 도달해 대기 중인 읽기를 실행할 수 없으면 스트림은 해당 한도 코드와 `run_status: "stopped"`를 담은 `error`를 보냅니다. 해당 대화에서는 새 메시지를 보낼 수 있습니다. 읽기 승인 모드에서 커서를 사용한 호출은 `cursor_expired`를 반환하며 새 조회 또는 명시적인 줄 범위가 필요합니다. 읽기 승인이 필요할 때 매니페스트가 달라지면 검증용으로도 이전 조회를 반복하지 않습니다. 수동 재개와 미리 보기에서는 본문을 다시 읽지 않고 개요를 갱신할 수 있습니다. 이후 조회에는 새 승인이 필요합니다.

### 실행 구간과 모델 인계

실행 저장소는 프로필, 정책, Provider 식별자를 실행 구간(`segment_id`)에 묶고 체크포인트에 증가하는 일시 중지 리비전을, 실행 점유마다 증가하는 소유권 리비전을 연결합니다. 일시 중지한 실행을 다른 모델로 인계하려면 먼저 `PATCH /api/conversations/{conversation_id}/profile`로 대상 프로필을 저장한 뒤 `POST /api/work-runs/{run_id}/resume`에 `conversation_id`, `expected_conversation_version`, `target_profile_id`, `expected_profile_revision`, `expected_checkpoint_revision`, `expected_execution_revision`을 함께 전달합니다.

- **이식 가능한 인계 자료**: 원래 요청, 완료된 공개 메시지, 정규화된 원본 도구 결과 및 참조 범위, 미실행 요청을 구분해 구성하며(포함된 이전 작업까지 모든 추론 제외), 원본 기록을 바꾸거나 모델·도구 호출을 만들지 않습니다. 미지원 참조나 누락 결과가 있으면 HTTP `409` (`handoff_input_unavailable`)로 준비를 거절합니다.
- **정책 검사, 충돌, 원자적 확정**: 대상 프로필의 연결, 메모리 권한, 입력 예산, 출력 제한을 적용합니다(리비전 불일치는 HTTP `409` (`handoff_conflict`), 미설정 대상은 HTTP `409` (`handoff_target_unavailable`), 메모리 불허는 HTTP `409` (`handoff_memory_policy`), 입력 차단은 HTTP `413` (`handoff_input_blocked`), 도중 정책·대상 변경은 SSE `handoff_target_changed`). 전환은 대상 모델의 첫 정상 출력과 허용된 도구 요청 저장 후 원자적으로 확정되며 미실행 도구는 대상 모델이 새로 판단합니다. 확정 전 실패 시 출발 체크포인트와 만료 기한은 보존하고 시도한 호출, 비용, 활성 시간은 누적합니다.
- **연결 지문과 정리**: 연결 검증은 표시 이름을 제외한 실제 요청 설정을 비교하므로 프로필 이름을 바꿔도 유효한 체크포인트를 재개할 수 있으며 실행에는 시작 시점 이름을 유지합니다. 종료, 만료, 삭제 시 모든 구간의 비공개 입력과 추가 첨부 점유를 해제하며 활동과 사용량은 보존합니다.

### 요청 정리 상태

`GET /api/chat/status?conversation_id=<conversation_id>`는 현재 요청 정리를 최대 10초 기다린 뒤 `conversation_id`와 `in_progress`를 반환합니다(새 채팅의 `start` 이벤트 전에는 `workspace_session_id=<session_id>`로 조회). 반복 폴링, Provider 호출, MCP 실행, 폴더 조회 없이 정리 이벤트를 기다리며 시간 초과 후 `in_progress: true`이면 점유를 유지합니다. 취소나 재개 API가 아닙니다.

### 저장된 활동과 근거

`GET /api/conversations/{conversation_id}/work-runs`는 최신 실행 20개와 `next_before`(`before`로 이전 페이지 조회)를, `GET /api/conversations/{conversation_id}/work-runs/{run_id}?offset=0`은 모델 원문 없이 실행 메타데이터, 합계, 순서대로 정렬한 30개 단계, `next_offset`을 반환하며 두 응답 모두 검증된 `message_link.user_index`와 `assistant_index`(미연결 시 `null`)를 포함합니다. `GET /api/conversations/{conversation_id}/work-runs/{run_id}/evidence?response_id=...&call_id=...`(구간 간 ID 중복 시 `&segment_id=...` 필수, 모호한 조회 거절)는 원본 도구 결과 한 건을 반환합니다. 세 엔드포인트 모두 대화 소유권을 확인하며 Provider나 MCP 호출을 만들지 않습니다.

활동 페이지에서 승인한 파일 변경에 대응하는 쓰기 저널이 있으면 `steps[].write_result`를 반환합니다. 결과에는 `status`(`pending`, `applied`, `unchanged`, `conflicted`, `needs_recovery`), Workspace 상대 경로 `path`, `approval_revision`, `proposal_revision`, `checked_at`, 확인 가능한 사유 코드 `reason`과 `recovery_required`가 포함됩니다. 결과를 기록하기 전에는 `checked_at`이 `null`입니다. 쓰기 결과는 실행 전체의 상태와 별도로 Stop 이후에도 남으며 이후 복구 검사 결과를 반영합니다. 저장된 결과를 확인할 수 없으면 `write_result`에 `status: "unavailable"`만 포함합니다. 활동 응답에는 `Cache-Control: no-store`를 적용합니다.

연결된 로컬 되돌리기가 있는 파일 변경은 [Workspace 되돌리기](#workspace-되돌리기)의 결과 형식으로 최신 `undo_result`도 반환합니다. 기존 `write_result`는 원래 모델이 요청한 쓰기 결과를 나타냅니다.

생성, 삭제, 이름 변경 결과에는 `operation`(`create`, `delete`, `rename`)이 추가되며 이름 변경에는 `destination`도 포함됩니다.

검토 자료를 보존한 파일 변경 단계는 `edit_review_available: true`를 반환합니다. 해당 단계의 근거 조회 응답은 저장된 경로, 시각, 결정, 리비전, 줄 수와 diff를 담은 `edit_review`를 포함합니다. 추가 동작에는 [승인 대기 중인 검토](#승인-대기-중인-파일-변경-검토)와 같은 동작별 필드를 포함합니다. 검토 자료는 결정한 정확한 호출에 연결되며 현재 파일이나 등록된 도구 정의가 바뀌어도 조회할 수 있습니다. 범위 기반 권한의 과거 검토는 저장된 권한, 원래 요청과 체크섬을 기록한 검토 자료를 검증합니다. 실행을 이어갈 때는 실행 가능한 도구 계약도 검증합니다. 근거 조회 응답에는 `Cache-Control: no-store`를 적용합니다.

변경 묶음은 개별 활동 단계와 저장된 `edit_review`에 `approval_group`을 제공합니다. 이 객체는 `approval_revision`, 1부터 시작하는 `member_index`, `member_count`, `decision`(`approve`, `deny`, `reassess`, 미결정 시 `null`)을 포함합니다. 결정 없이 종료되어도 `decision`은 `null`입니다. 활동 조회는 해당 동작에 실행권이 부여되었는지 나타내는 `started`도 포함합니다. 실제 쓰기 결과는 확인할 수 있는 경우 별도의 `write_result`에 기록합니다. 각 동작은 고유한 `call_id`를 유지하며 하나의 변경안 리비전과 검토 체크섬을 공유합니다. 변경 묶음을 일부 적용한 뒤 사용자가 일시 중지하면 같은 응답의 남은 호출은 도구 오류 및 활동 결과에 `skipped_after_group_pause`를 기록합니다.

### Explore project 도구

Explore 턴에는 `helios_project_list_files`, `helios_project_search_filename`, `helios_project_search_text`, `helios_project_read_file`을 등록하며 여러 함수 호출은 순서대로 직렬 실행해 같은 구간 안에서 모델 메시지, 함수 호출, 암호화 추론 상태, `call_id` 연결 결과를 재사용하고 중간 텍스트와 최종 답변을 분리합니다. 디렉터리에 `helios_project_read_file`을 호출하면 `file_required`를 반환합니다. `helios_project_search_filename`은 `match`(`exact` 또는 유니코드 정규화 및 대소문자 변환을 적용하는 `contains`)와 최대 7개의 `alternatives`를 지원합니다.

부분 결과는 `complete: false`로 표시하며 항목이 0개일 수 있습니다. 자동 읽기에서는 현재 세션에서 사용할 수 있는 `next_cursor`를 반환합니다. `project_read_approval: "ask"`이면 다음 승인된 읽기는 새 세션에서 시작하므로 모델에 `next_cursor: null`을 전달합니다.

도구 인자는 직렬화 UTF-8 JSON 기준 `16 KiB`로 제한되며 초과 시 원래 `call_id` 결과에 `mcp_argument_limit`를 반환해 남은 한도 내에서 재호출할 수 있게 합니다. 입력 추정과 **Block** 모드는 함수 정의, 탐색 지침, 누적 결과를 포함하며 진행 중 실행은 요약하거나 거절 후 자동 재요청하지 않습니다. 탐색은 `store: false`와 `reasoning.encrypted_content`를 요청하며(재사용 불가 추론 반환 시 호환 오류로 중지, [OpenAI 함수 호출 문서](https://developers.openai.com/api/docs/guides/function-calling)와 별개로 Deployment별 확인 필요) 세 `exploration_limits` 필드(`max_model_calls`, `elapsed_time_target_seconds`, `cost_goal_usd`)는 모두 기본 `null`이고 메모리 요약 제한·집계와는 독립적입니다.

### Workspace 변경안

채택된 변경안은 실행 메타데이터에 `proposal_revision`을 노출하며 검토 기록과 채택 답변이 온전하면 실행 조회 시 중단된 공개를 복구할 수 있습니다. `GET /api/conversations/{conversation_id}/work-runs/{run_id}/proposal`은 `run_id`, `revision`, `created_at`, `review_sha256`, `path`, `workspace_name`, `status`, `reason`, `added_lines`, `removed_lines`를 반환합니다. `?revision=N`을 지정하면 1 기반 `old_start_line`과 `new_start_line`, `old_line_count`, `new_line_count`, 정렬된 행(`kind`: `context`, `removed`, `added`; 줄 끝을 뺀 `text`; `ending`: `lf`, `crlf`, `cr`, `none`; `text`는 데이터로 취급)을 담은 `hunks`를 함께 반환합니다.

`status`는 분기와 대상이 검사 통과 시 `ready`, 대상이나 권한 충돌 시 `stale`, 로컬 검사 실패 시 `unavailable`, 원래 답변이 현재 분기에서 빠졌으면 `historical`이며 고정된 diff는 어느 상태에서도 같습니다. 초안이나 없는 리비전은 HTTP `404`, 손상된 검토 기록은 HTTP `409` (`proposal_data_unavailable`)를 반환합니다. HTTP `200`, `404`, `409` 응답에는 `Cache-Control: no-store` 헤더가 붙습니다. 이 엔드포인트는 Workspace 파일을 수정하거나 모델을 호출하지 않습니다. 모델의 변경안 생성과 적용은 후속 작업입니다.

### 승인 대기 중인 파일 변경 검토

`edit_project_files`는 실행의 Workspace 범위에서 Explore를 포함하며 편집, 생성, 삭제, 이름 변경을 지원합니다. 기존 범위 기반 편집 전용 실행은 저장된 함수를 유지합니다. 단일 대상을 고정하는 `edit_project_file` 권한은 내부 검증용입니다.

도구 선택과 채팅 시 Windows의 로컬 고정 NTFS 볼륨인지 확인합니다(사용 불가 시 HTTP `409`, `project_write_platform_unsupported`). 채팅 시에는 Workspace 체크포인트도 검증할 수 있어야 합니다(`edit_approval_unavailable`). 개별 경로는 실행 중 검증합니다.

파일 읽기에 성공하면 같은 구간의 모델 재생 입력에 `edit_base_ref`를 포함할 수 있습니다. 읽기 결과에 UTF-8 BOM이 포함되면 `edit_content_start: 3`으로 편집 가능한 첫 바이트를 표시합니다. 범위 기반 권한에서 읽은 내용으로 편집 기준을 만들 수 없으면 `edit_base_error.code`에 사유를 표시합니다. 확인된 비텍스트 형식의 경우 `project_edit_unsupported_format`을 반환합니다. 이러한 필드는 같은 구간의 모델 재생 입력에만 포함하며 저장된 읽기 결과는 변경하지 않습니다.

`helios_project_edit_file`은 발급된 참조를 `base_ref`로 받고 교체할 내용을 순서대로 받습니다. 범위 기반 권한은 같은 실행과 구간에서 앞서 완료한 읽기 기록으로 대상을 확인합니다. 쓰기가 확인되면 해당 파일의 기존 편집 참조를 폐기합니다. 다른 파일의 유효한 참조는 유지하며 수정한 파일은 다시 확인한 읽기로 새로운 편집 기준을 만들 수 있습니다. 편집 기준이 없거나 일치하지 않거나 폐기 또는 변경되었으면 도구 결과에 `proposal_base_mismatch`를 기록하고 다음 모델 호출 전에 Workspace 근거 정책을 적용합니다. 지원하지 않는 쓰기 경로나 메타데이터도 승인 요청 전에 도구 오류로 반환합니다.

확장된 범위 기반 권한에는 `helios_project_create_file`(`path`, `content`), `helios_project_delete_file`(`base_ref`), `helios_project_rename_file`(`base_ref`, `destination`)이 포함됩니다. 생성 및 이름 변경에는 기존 디렉터리 내에 비어 있는 정확한 Workspace 상대 경로가 필요합니다. 생성은 빈 내용을 포함한 정확한 UTF-8 텍스트를 받습니다. 삭제와 이름 변경에는 앞서 검증한 읽기가 필요합니다. 범위 기반 모델 작업 흐름에서는 한 응답의 연속된 독립 변경이 하나의 승인을 공유할 수 있습니다. 검증된 묶음에 포함되지 않은 호출은 원래 순서대로 처리합니다.

파일 변경이 승인을 기다리면 대화와 작업 이력 API가 반환하는 현재 `approval_run`에 `pending_change_review`가 포함됩니다. 페이지로 나뉜 작업 이력의 해당 항목과 활동 조회의 `run` 객체에도 같은 정보가 포함됩니다. 이 필드는 `approval_revision`, `proposal_revision`, `approval_expires_at`을 담습니다. 편집 메타데이터에는 원래 호출 인자가 포함되지 않습니다. `GET /api/conversations/{conversation_id}/work-runs/{run_id}/change-review`는 두 리비전을 쿼리 매개변수로 받아 정확한 대기 호출, 저장된 검토 자료의 체크섬, 원래 메시지와 Workspace 바인딩을 확인합니다.

Workspace 범위의 편집 검토는 현재 구간의 저장된 목록 지문과 권한을 확인합니다. 권한이 유지되고 지문이 달라졌을 때만 응답에 `workspace_changed: true`를 추가합니다. 필드가 없으면 변경 여부를 확인하지 못했을 수도 있습니다. 검토 조회만으로는 모델을 호출하거나 동작을 승인하지 않습니다. 재검토 요청 시 서버가 다시 검사합니다.

응답에는 `run_id`, 변경안 `revision`, `approval_revision`, `approval_expires_at`, `created_at`, `review_sha256`, `path`, `workspace_name`, `status: "waiting_approval"`, 줄 수와 저장된 변경안과 같은 형식의 `hunks`가 포함됩니다. 생성, 삭제, 이름 변경에는 `operation`과 `byte_count`도 포함됩니다. 생성 및 삭제에는 `has_bom`이, 이름 변경에는 `destination`과 빈 diff가 포함됩니다. 일반 편집 검토는 기존 응답 필드를 유지합니다. HTTP `200`, `404`, `409` 응답에는 `Cache-Control: no-store` 헤더가 붙습니다. 승인 결정과 현재 파일 검증은 쓰기 흐름에서 처리합니다.

변경 묶음의 `pending_change_review`는 `member_count`를 추가로 반환합니다. 검토 응답에는 같은 공통 식별 정보, 승인 정보와 Workspace 필드에 더해 순서대로 정렬된 `operations` 배열을 포함합니다. 각 동작은 경로, 명시적 `operation`(`edit`, `create`, `delete`, `rename`), 줄 수, `hunks`와 동작별 필드를 담습니다. 묶음의 검토 자료는 반환된 `revision`과 `review_sha256`을 공유합니다.

소유 대화에서 실행을 찾을 수 없거나 대기 중인 파일 변경이 없으면 HTTP `404`를 반환합니다. HTTP `409`는 오래된 리비전(`approval_conflict`), 바뀐 대화나 Workspace 바인딩(`approval_context_changed`), 호출 또는 검토 자료의 불일치(`approval_action_changed`), 검토 자료 누락 또는 손상(`proposal_revision_changed`, `proposal_data_unavailable`)을 나타냅니다.

대기 중인 개별 파일 변경 또는 변경 묶음을 결정하려면 [승인 요청](#읽기-승인) 필드와 `expected_proposal_revision`을 `POST /api/work-runs/{run_id}/approval`에 보냅니다. 오래되었거나 이미 처리된 결정은 `approval_conflict`를 반환합니다. 승인하면 쓰기 전에 정확한 기준 리비전과 검토 자료를 확인합니다. 입력으로 직접 선택한 Workspace 파일은 같은 실행의 변경 대상이 될 수 없습니다(`project_write_selected_input`). 이름 변경에서는 원본과 새 경로 모두 이 규칙을 따릅니다. 사전 검사에 실패하면 HTTP `409`를 반환하고 승인 대기 상태를 유지합니다. 승인한 대상의 처리 중인 예약(`project_write_target_busy`) 또는 미확정 복구로 인한 쓰기 제한(`project_write_recovery_required`)도 이에 해당합니다. 스트림은 첫 배치 전에 저널 예약 및 묶음을 다시 검사합니다. 거절하면 검토한 동작마다 거절 결과를 기록하고 같은 응답의 이후 미검토 호출을 건너뜁니다.

승인 스트림에서 `project_checkpoint_unavailable` 오류가 발생하면 파일 체크포인트를 저장하지 못해 해당 변경을 적용하지 않은 것입니다. 묶음에서 앞서 적용한 변경은 유지합니다.

같은 리비전 쌍과 `decision: "reassess"`로 범위 기반 변경안을 다시 검토하도록 요청할 수 있습니다. 같은 실행에서 이미 적용한 변경은 저널과 실행 기록이 일치해야 합니다. 읽기 승인에는 사용할 수 없습니다. 저장된 Workspace 목록 지문과 차이가 없으면 HTTP `409`(`approval_not_stale`), 갱신한 입력이 한도를 넘으면 HTTP `413`(`resume_refresh_input_blocked`)을 반환합니다. 저장 입력을 불러오거나 갱신할 수 없으면 HTTP `409`(`resume_evidence_changed`)와 `evidence_issue: "saved_input_unavailable"`을 반환합니다. 사전 검사 실패 시 검토는 대기 상태로 남습니다.

요청을 수락하면 `start` 이벤트에 `workspace_refreshed: true`를 포함합니다. 기존 변경안과 같은 응답의 남은 호출은 실행하지 않고 `superseded`로 기록합니다. 재검토는 추가 Provider 호출과 비용을 발생시킬 수 있습니다. 새 변경안은 별도로 승인해야 합니다.

개별 동작의 쓰기 결과를 기록하면 승인 후 스트림은 `phase: "tool_completed"`와 `write_result`를 담은 `work_progress`를 보냅니다. `phase: "tool"` 이후 대상 충돌로 쓰기를 시작하지 못한 사실을 확인하면 같은 호출의 `tool_completed`에 `failed: true`와 `approval_outcome: "skipped_after_workspace_change"`를 담습니다. 이 이벤트는 `write_result` 없이 일시 중지나 갱신 전에 보냅니다. 적용이 확인된 변경은 [활동 조회 API](#저장된-활동과-근거)에 남습니다.

승인 후 쓰기를 예약하기 전에 Workspace가 바뀌면 남은 호출의 미실행 여부를 확인하고 `skipped_after_workspace_change`를 기록합니다. 기본적으로 첫 변경 전에는 `run.pause_reason`을 `workspace_changed_before_write`로, 묶음을 일부 적용한 뒤에는 `workspace_changed_after_write`로 지정해 `paused` 이벤트를 보냅니다. 수동 재개와 허용된 자동 재계획 모두 이미 적용한 변경과 건너뛴 변경을 구분합니다. 새 변경에는 새 승인이 필요합니다.

쓰기 결과가 확인된 뒤 다른 경로에서도 변경이 감지되면 기존 근거와 남은 승인을 다시 검사합니다. 둘 다 유효하면 자동 갱신 횟수를 차감하지 않고 계속합니다. 근거가 바뀌면 갱신 정책을 적용하고, 남은 승인을 폐기해야 하면 일시 중지하거나 허용된 범위에서 재계획합니다.

쓰기 직후 결과와 Workspace 상태를 함께 검증할 수 없으면 실행을 중단하고 SSE 오류와 저장된 `run.failure`에 `evidence_issue: "workspace_changed_after_write"`를 기록합니다. 적용하지 못한 묶음 동작이나 복구가 필요한 쓰기도 후속 동작과 다음 모델 호출을 차단합니다.

### Workspace 쓰기 복구

쓰기 복구는 쓰기가 중단됐거나 적용 결과를 확인할 수 없는 시도를 처리합니다. 기록된 결과를 다시 확인하거나, 교체가 중단될 때 보관한 원본을 복원하거나, 사용자가 현재 상태를 검토한 뒤 이후 쓰기에 대한 제한을 해제할 수 있습니다.

`GET /api/conversations/{conversation_id}/work-runs/{run_id}/write-recovery`는 저장된 쓰기 시도 한 건을 검토합니다. 두 메서드 모두 `segment_id`, `response_id`, `call_id`를 쿼리 매개변수로 받습니다. 선택 매개변수 `undo_id`를 지정하면 해당 쓰기에 직접 연결된 정확한 로컬 되돌리기를 대상으로 합니다. 응답에는 기록된 `result`, 가능한 `actions`, 불투명한 검토 리비전 `revision`, `null`일 수 있는 `current_file_bytes`와 `observed_reason`이 포함됩니다. 상태 수용이 가능한 이름 변경 또는 복원의 경우 `entries`에 검토한 모든 상대 경로, `kind`(`vacant`, `file`, `directory`), `null`일 수 있는 `size_bytes`와 내용 검증 여부인 `content_verified`를 제공합니다. 복원은 `original_custody`(`missing` 또는 `present`)도 제공합니다. `present`는 비공개 항목의 존재를 확인한 상태입니다. 미리 보기는 파일과 시도의 상태를 유지합니다. 쓰기가 진행 중이거나 시도가 종결되었으면 복구 동작을 선택할 수 없습니다.

같은 경로의 `POST`는 `action`과 `expected_revision`을 받습니다. `recheck`는 상태를 다시 검사해 판정을 기록합니다. `restore`는 보관한 원본을 검증하고 대상 이름이 비어 있을 때 복원합니다. `acknowledge`는 검토한 상태를 재확인한 뒤 해당 쓰기 제한을 해제합니다. 이름 변경은 양쪽 경로, 복원은 승인된 경로와 비공개 원본의 존재 또는 검증된 부재를 다시 확인합니다. 이 두 가지의 상태 수용 동작은 저널만 변경합니다. 응답은 기존 판정을 보존한 갱신된 `result`를 반환하며 상태를 수용한 복원에는 `acknowledged_custody`가 포함됩니다.

원래 대화와 독립적으로 명시적으로 선택한 Workspace에서 복구할 수도 있습니다. 역방향 삭제의 복원 및 소유 기록이 삭제된 쓰기를 포함합니다.

| 메서드 및 경로 | 용도 |
| --- | --- |
| `GET /api/workspace/write-recoveries` | 선택한 실제 Workspace의 중단된 쓰기를 페이지별로 조회. |
| `GET /api/workspace/write-recoveries/{attempt_id}` | 공통 복구 계약으로 정확한 쓰기 기록을 검토. |
| `POST /api/workspace/write-recoveries/{attempt_id}` | 검토한 결정 또는 요건을 충족한 종결 기록의 명시적 정리를 요청. |

선택한 Workspace를 사용하는 경로는 `workspace_session_id`, `workspace_revision`과 선택 매개변수 `conversation_id`를 받습니다. 목록은 `offset`, `limit`(기본값 `20`, 최댓값 `50`), `include_resolved`(기본값 `false`)를 받습니다. 각 쓰기 기록의 `id`, `result` 및 `null`일 수 있는 `owner`로 구성된 `items`와 `next_offset`, `unverifiable_records`를 반환합니다. 개별 검토는 공통 필드에 `id`와 `owner`를 추가합니다. 목록, 검토 및 결정 응답에서 로컬 역방향 변경의 `result`에는 해당 `id`, `undo_of`와 승인한 검토 `revision`이 포함됩니다. 과거 소유 기록이 없고 보관 원본과 관련 없는 연결 기록 전체가 종결된 경우 `forget`을 제공할 수 있습니다. 이때 해당 연결 기록만 참조하던 종결된 체크포인트 기록도 함께 정리합니다. `id`와 제거한 전체 쓰기 기록 수인 `forgotten`을 반환하며 파일은 변경하지 않습니다. 보관 원본과 연결된 기록은 [보관 원본 검토](#workspace-보관-원본)에서 정리합니다.

해당 Workspace에 속하는 시도가 없으면 HTTP `404`, 검토 내용이 바뀌었거나 해당 동작을 할 수 없으면 HTTP `409`를 반환합니다. 저널 오류로 검토 자료를 불러오거나 복구 결과를 확인할 수 없으면 `project_write_journal_unavailable` 코드와 HTTP `503`을 반환합니다. 결정을 다시 시도하기 전에 복구 검토를 새로 불러와 저장된 상태를 확인합니다. 성공 응답과 해당 오류 응답에 `Cache-Control: no-store`를 적용합니다. 이러한 동작은 Provider를 호출하지 않습니다.

### Workspace 되돌리기

`GET /api/conversations/{conversation_id}/work-runs/{run_id}/write-undo`는 저장된 쓰기 시도를 되돌리기 위한 읽기 전용 검토 자료를 준비합니다. 원래의 `segment_id`, `response_id`, `call_id`를 받습니다. 응답에는 불투명한 `revision`, 원래 쓰기 결과인 `source`, 되돌리기의 `operation`, `path`, `hunks`, `added_lines`, `removed_lines`가 포함됩니다. 이름 변경 검토에는 `destination`과 `byte_count`, 생성과 삭제 검토에는 `byte_count`와 `has_bom`도 포함됩니다. `restores_retained_original`이 참이면 생성 미리 보기는 삭제 시 보관한 정확한 원본과 메타데이터의 복원을 의미합니다.

검토하려면 현재 파일과 경로, 요건을 충족하는 종결된 원래 쓰기 시도를 검증할 수 있어야 하고, 영향받는 경로에 미확정 쓰기 예약이 없어야 합니다. 원래 쓰기에 대해 이미 적용했거나 결과가 미확정인 되돌리기가 있어도 검토할 수 없습니다. 편집에는 원래 봉인한 diff가 필요합니다. 삭제 원본은 폐기 요청이 기록되지 않은 상태여야 합니다.

같은 경로의 `POST`에 `expected_revision`을 전달해 표시된 되돌리기를 명시적으로 승인합니다. 대화에 진행 중인 요청, 일시 중지된 실행이나 미결정 승인이 없어야 하며, 서버는 정확한 검토 근거를 재확인하고 별도의 로컬 쓰기를 예약한 뒤 적용합니다. 이미 예약한 검토 리비전을 다시 제출하면 기록된 결과를 반환합니다. 미적용으로 확정된 뒤에는 검토 대상의 내용이 같아도 새 검토에 새로운 리비전을 부여합니다.

`GET /api/conversations/{conversation_id}/work-runs/{run_id}/write-undo/result`는 최신 연결 `result`를 반환하며, 선택 매개변수 `revision`으로 특정 결과를 조회할 수 있습니다. 두 결과 반환 경로는 원래 단계의 식별 매개변수를 받습니다. 결과에는 일반 쓰기 결과, 로컬 시도의 `id`, 원래 쓰기 ID인 `undo_of`, 승인한 검토 `revision`이 포함됩니다. `operation`은 `edit`, `delete`, `rename`, `restore` 중 하나이며 `restore`는 보관 원본 자체의 이동을 의미합니다. [쓰기 복구 API](#workspace-쓰기-복구)에 로컬 `id`를 `undo_id`로 전달해 복구할 수 있습니다.

생성을 되돌려 삭제했던 파일의 보관 원본을 나중에 복원하면 로컬 삭제 결과에 같은 형식의 `restoration_result`가 포함됩니다. 기존 삭제 결과는 보존합니다. [보관 원본 API](#workspace-보관-원본)에서 해당 원본의 쓰기 기록 ID로 검토, 복원 및 재검사를 수행합니다.

대화에 해당하는 시도나 결과가 없으면 HTTP `404`, 과거 근거를 확인할 수 없거나 검토가 바뀌었거나 요청이 진행 중인 경우에는 HTTP `409`를 반환합니다. 저널 처리 결과를 확인할 수 없으면 `project_write_journal_unavailable` 코드와 HTTP `503`을 반환합니다. 연결이 끊기면 예약 전에는 결정을 취소하며, 예약 뒤에는 로컬 작업을 마무리해 결과를 조회할 수 있도록 합니다. 되돌리기 경로의 성공 응답과 해당 오류 응답에는 `Cache-Control: no-store`를 적용합니다. 되돌리기는 Provider를 호출하지 않습니다.

### Workspace 보관 원본

이 경로들은 `workspace_session_id`와 `workspace_revision`, 선택 매개변수 `conversation_id`로 명시적으로 선택한 Workspace를 확인합니다. 선택된 실제 루트에서 삭제 원본을 조회하며, 원래 대화나 실행이 삭제된 경우도 포함합니다. 저장한 루트의 절대 경로 철자와 식별 정보가 현재 선택과 일치해야 합니다.

| 메서드 및 경로 | 용도 |
| --- | --- |
| `GET /api/workspace/retained-originals` | 선택한 Workspace의 보관 원본을 페이지별로 조회. |
| `GET /api/workspace/retained-originals/{attempt_id}` | 정확한 원본과 가능한 동작을 검토. |
| `POST /api/workspace/retained-originals/{attempt_id}` | 검토한 `action`과 `expected_revision`을 제출. |

목록은 페이지의 `items`, `next_offset`, `unverifiable_records`를 반환합니다. `offset`(기본값 `0`), `limit`(기본값 `20`, 최댓값 `50`), `include_resolved`(기본값 `false`)를 받습니다. 후보 기록을 기준으로 페이지를 나누므로 필터링되거나 현재 권한에 속하지 않는 항목을 제외하면 반환한 항목 수가 더 적을 수 있습니다. 손상된 기록은 경로를 노출하지 않고 개수를 집계합니다.

각 검토에는 쓰기 기록의 `id`, 상대 경로 `path`, `state`, 검증된 논리적 크기 `size_bytes`(또는 `null`), `reason`, 가능한 `actions`, 불투명한 `revision`이 포함됩니다. 쓰기 및 폐기 상태의 시각, 원래 `write_status`와 되돌리기로 삭제된 파일의 `undo_of`도 제공합니다. `owner`는 저장된 대화와 실행이 모두 남아 있을 때 해당 식별 정보를 제공하며 없으면 `null`입니다. 검증된 원본은 `retained`, 명시적 폐기를 요청한 뒤에는 `discard_pending` 상태가 됩니다. `busy`, `recovery_required`, `unavailable`이면 동작이 제한됩니다. `restored` 또는 `discarded`로 확정된 원본과 원본 부재를 수용한 `original_missing`은 정확한 ID로 조회할 수 있으며 현재 상태를 검증할 수 있으면 기본 보관 목록에서 제외됩니다.

결정하기 전에 개별 원본을 검토합니다. 개별 검토에는 `null`일 수 있는 정확한 `restore_review`, `restore_unavailable_reason`과 가능한 복원, 재검사 및 기록 정리 동작을 추가합니다. `restoration_result`는 최신 연결 복원 결과가 있을 때 해당 내용을 제공합니다. 미확정 복원의 `id`로 선택한 Workspace의 [쓰기 복구 API](#workspace-쓰기-복구)에서 현재 상태를 검토하고 수용할 수 있습니다. 존재한다고 수용한 비공개 원본은 이후 복원하거나 폐기하기 전에 무결성을 검증해야 합니다. 목록에는 상세 복원 미리 보기가 포함되지 않습니다.

| 동작 | 필요한 리비전 | 처리 내용 |
| --- | --- | --- |
| `discard` | `revision` | 검증한 원본을 제거하기 전에 명시적 요청을 기록합니다. 현재 대상 파일을 보존합니다. 검증한 원본이 이미 제거되었어도 대기 중인 정리를 재시도할 수 있습니다. |
| `restore` | `restore_review.revision` | 현재 Workspace에서 검증된 원본을 비어 있는 이름으로 복원합니다. 갱신된 검토 및 정확한 로컬 `result`를 반환합니다. 이미 예약한 리비전을 다시 제출하면 해당 결과를 조회합니다. |
| `recheck` | `revision` | 중단된 복원의 관찰 결과를 기록합니다. 파일을 이동하지 않으며 현재 Workspace 권한이 일치할 때 사용할 수 있습니다. |
| `forget` | `revision` | 원래 소유 기록이 삭제되고 모든 보존 의무가 해결된 연결 쓰기 기록 전체를 제거합니다. `id`와 함께 정리된 체크포인트 기록을 포함한 전체 쓰기 기록 수(`forgotten`)를 반환합니다. 파일은 변경하지 않습니다. |

`forget`을 제외한 결정은 갱신된 검토를 반환합니다. 경쟁 파일이 있으면 복원을 차단하고 해당 파일을 보존합니다. 종결된 보존 기록은 요건을 충족하는 검토에서 명시적으로 정리할 때까지 조회할 수 있습니다. 읽을 수 없는 소유 기록은 삭제된 것으로 간주하지 않습니다. 원본이 없거나 해당 Workspace에 속하지 않으면 HTTP `404`, 권한이 변경됐거나 해당 동작을 할 수 없으면 HTTP `409`, 저널 오류가 발생하면 `project_write_journal_unavailable` 코드와 HTTP `503`을 반환합니다. 성공 응답과 해당 오류 응답에는 `Cache-Control: no-store`를 적용합니다. 이러한 동작은 Provider를 호출하지 않습니다.

## 저장소 유지 보수 및 진단 API

아래 엔드포인트에는 별도 명시가 없는 한 다음 공통 접근 제한과 삭제 규칙을 적용합니다.

| 접근 수준 | 조건 (요청 거부 시 HTTP `403`, 필드 제한 시 해당 필드 생략) | 대상 엔드포인트 |
| --- | --- | --- |
| **로컬 루프백** | 루프백 피어 및 `localhost`, `127.0.0.1` 또는 `::1` 호스트 (WS는 동일 출처 확인 포함) | `GET /api/storage/usage`, `/api/storage/cache*`, `/api/storage/backups*`, `/api/storage/conversations*`, `/api/storage/attachments*`, `POST /api/storage/diagnostics`, `DELETE /api/storage/diagnostics/results/{scope}`, `POST /api/storage/maintenance`, `GET /api/storage/maintenance`(`recovery_*` 필드), `/api/storage/recovery/preview*`, `/api/storage/recovery/apply`, `WS /api/storage/recovery/picker/{token}` |
| **기본** | 허용된 `Host` 헤더가 정확히 하나 필요하며 피어의 루프백 여부는 무관 | `GET /api/storage/maintenance`(기본 필드) |

- **유지 보수 헤더와 작업 충돌**: 삭제, 예약, 확인 요청에는 각 절에 적은 `X-Helios-Maintenance` 헤더가 필요하며(미충족 시 HTTP `403`), 관리형 유지 보수 작업이 대기 중이면 정리·삭제 요청은 HTTP `409`를 반환합니다.
- **일괄 삭제 공통 계약**: `POST /api/storage/backups/remove`, `POST /api/storage/conversations/remove`, `POST /api/storage/attachments/remove`는 요청당 서로 다른 항목을 최대 100개까지 받으며 항목별 `outcome` (`removed`, `missing`, `changed`, `protected`, `unavailable`, `failed`; 첨부 사본은 `pending_removal` 포함)을 반환합니다.

### 로컬 저장 공간 집계

`GET /api/storage/usage`는 Helios 실행 컴퓨터에서 [앱이 관리하는 파일](architecture.ko-kr.md#저장-공간-사용량) 크기를 집계합니다. 동시 요청은 HTTP `409` (`storage_usage_in_progress`)를 반환합니다. 응답에는 UTC `measured_at`, `total_bytes`, `complete`, `categories` (`id`, `bytes`, `files`, `skipped`)가 포함되며 파일 경로나 저장 보고서는 만들지 않습니다(`complete`가 `false`이면 집계된 파일만 합산).

### 캐시 파일 조회

`GET /api/storage/cache`는 `tokenizer`, `basic`, `deep`, `recovery-preview`, `recovery-copy`, `tokenizer-staging`, `maintenance-staging` 항목을 `items` (`id`, `state`: `available`, `damaged`, `empty`, `busy`, `unavailable`, `protected` 중 하나, 선택적 `size_bytes`)로 반환합니다. 삭제 가능한 토크나이저는 `revision`, 유효 검사는 `finished_at`과 `result_id`, 손상 보고서는 `revision`을 포함합니다.

사용 가능한 임시 그룹은 `revision`과 `files`를 포함하며, `X-Helios-Maintenance: remove-cache-staging` 헤더와 함께 `DELETE /api/storage/cache/staging/{scope}?revision=<revision>`(`scope`: `tokenizer` 또는 `maintenance`)을 보내 삭제합니다(HTTP `204` 삭제·없음, HTTP `409` (`cache_staging_busy`, `cache_staging_changed`, `cache_staging_unavailable`), HTTP `500` 실패).

### 토크나이저 어휘 파일 삭제

`GET /api/storage/cache/tokenizer`는 `state`(`available`, `empty`, `busy`, `unavailable`)와 가용 시 `size_bytes`, `revision`을 반환합니다. `X-Helios-Maintenance: remove-tokenizer` 헤더로 `DELETE /api/storage/cache/tokenizer?revision=<revision>`을 보내면 삭제·없음 시 HTTP `204`, 충돌 시 HTTP `409` (`tokenizer_cache_changed`, `tokenizer_cache_busy`, `tokenizer_cache_unavailable`), 삭제 실패 시 HTTP `500`을 반환합니다. 이후 새 요청은 재설치 전까지 폴백을 사용하며 진행 중 인코더는 요청을 마칠 때까지 유지합니다.

### 마이그레이션 백업 조회 및 삭제

`GET /api/storage/backups`는 `registry` (`settings` 또는 `profiles`), `name`, `size_bytes`, UTC `modified_at`, `protected`, `revision`, `incomplete`를 반환합니다. `POST /api/storage/backups/remove`(`X-Helios-Maintenance: remove-migration-backups`)는 `{registry, name, revision}` 항목을 받아 일괄 삭제 공통 계약대로 처리합니다.

### 오래된 대화 조회 및 삭제

`GET /api/storage/conversations?updated_before=<시각>`은 시간대 정보가 포함된 기준 시각보다 이전에 마지막으로 갱신된 대화를 오래된 순으로 조회합니다(`offset` 기본 `0`, `limit` 기본 `50`, 최대 `100`). 응답에는 UTC 기준 시각, `total`, `next_offset`, `items` (`id`, `title`, `updated_at`, `state`: `available`, `protected`, `unavailable`; `available`과 `protected` 항목 모두 `size_bytes` 포함; `available`은 `revision`, `protected`는 `reason` 포함)가 들어갑니다.

`POST /api/storage/conversations/remove`(`X-Helios-Maintenance: remove-conversations`, `updated_before`, `{id, revision}` 목록)는 일괄 삭제 공통 계약대로 처리하며 첨부 참조만 해제하고 사용량과 작업 이력은 보존합니다.

### 첨부 사본 조회 및 삭제

`GET /api/storage/attachments` (`offset` 기본 `0`, `limit` 기본 `50`, 최대 `100`, 오래된 순)는 매니페스트 등록 사본의 `items`, `total`, `next_offset` (`attachment_id`, 표시 파일명, `created_at`, `state`, `size_bytes`, 가용 시 `revision`, 보호·불가 시 `reason`, 삭제 대기 시 `pending_removal: true`)을 반환합니다.

`POST /api/storage/attachments/remove`(`X-Helios-Maintenance: remove-attachment-copies`, `{attachment_id, revision}` 목록)는 일괄 삭제 공통 계약대로 처리합니다. 매니페스트 읽기 불가·미지원 시 `attachment_storage_unavailable`을 반환합니다.

### 기본 검사 실행

본문 없이 `POST /api/storage/diagnostics`를 보내면 설정, 프로필, 대화, SQLite 저장소를 읽기 전용으로 검사해 보고서를 저장합니다(저널·WAL 보조 파일 시 보류해 `complete: false`). 검사 중 재요청하면 HTTP `409` (`storage_check_in_progress`)를 반환합니다. 응답에는 `scope`, `complete`, `summary`, `findings`, `omitted_findings`, `has_attachment_recovery_candidates` 등 보고서 필드가 최상위에 포함되며 `id`, `finished_at`, `saved`가 함께 반환됩니다. 저장에 실패하면 `saved`가 `false`가 되며 새 검사 결과는 그대로 응답에 포함됩니다.

### 심층 검사 예약

`X-Helios-Maintenance: deep-check` 헤더로 `POST /api/storage/maintenance`를 보내면 관리 실행기가 HTTP `202`와 `id`, `status: "pending"`을 반환한 뒤 서버를 종료해 검사합니다. 관리 실행기 미사용·대기 중 작업 존재 시 HTTP `409`를 반환합니다.

### 저장된 결과 조회

`GET /api/storage/maintenance`는 `available`, `basic`, `job` (`id`, `status`, `finished_at`과 `report` 또는 `message`; 없으면 `null`)을 반환하며, **로컬 루프백** 조건을 충족하면 `recovery_preview`와 `recovery_copy`도 함께 반환합니다. 두 보고서는 `scope`(`basic` 또는 `deep`), `complete`, `summary`(`problems`, `review`, `deferred`), 최대 50개의 `findings`(`path`, `status`, `code`, `message`), `omitted_findings`, `has_attachment_recovery_candidates`를 포함합니다. 오프라인 검사 범위는 [독립 실행 진단](architecture.ko-kr.md#독립-실행-진단)을 참고합니다.

### 저장된 검사 결과 삭제

`X-Helios-Maintenance: remove-check-result` 헤더와 `result_id=<UUID>` 또는 `revision=<64자리 hex>`(손상 캐시용) 중 정확히 하나를 지정해 `DELETE /api/storage/diagnostics/results/{scope}`(`basic` 또는 `deep`)를 보냅니다. 둘 다 있거나 둘 다 없으면 HTTP `422`, 삭제·없음 시 HTTP `204`, 충돌 시 HTTP `409` (`storage_check_result_changed` 또는 `storage_maintenance_in_progress`), 삭제 실패 시 HTTP `500`을 반환합니다.

### 첨부 복구 미리 보기

`POST /api/storage/recovery/preview`(`X-Helios-Maintenance: recovery-preview`, JSON `backup_path`)는 오프라인 백업 미리 보기를 예약합니다(HTTP `202`, 심층 검사와 단일 오프라인 슬롯 공유; 잘못된 폴더 HTTP `400`, 불가·사용 중 HTTP `409`). `GET /api/storage/recovery/preview`는 `available`과 `job`(`verified`, `unresolved`, `path`·`problem`·`backup`·`size_bytes`를 담은 최대 50개 첨부 행, `omitted_attachments`, `can_apply`)을 반환합니다. `POST /api/storage/recovery/preview/backup`(`X-Helios-Maintenance: recovery-preview-backup`, `preview_id`, `backup_path`)은 유지 보수 예약 없이 폴더 일치 여부만 확인해 HTTP `204`를 반환합니다. 적용이나 깨끗한 심층 검사로 정리된 미리 보기는 사용할 수 없습니다.

### 복구 사본 만들기

`POST /api/storage/recovery/apply`(`X-Helios-Maintenance: recovery-apply`, JSON `preview_id`, `backup_path`, `output_dir`)는 검증된 복구 사본 생성을 예약해(HTTP `202`; 잘못된 디렉터리 HTTP `400`, 불가·사용 중·만료·불일치·기존 폴더 존재 HTTP `409`) `helios-recovered-<하이픈 없는 미리 보기 UUID>` 폴더를 생성한 뒤 활성 저장소로 재시작합니다. `GET /api/storage/recovery/apply`는 `preview_id`, `output`, `restored`, `unresolved`, `diagnostics`를 포함한 동일 상태 구조를 반환합니다. 저장소 사본 범위는 [오프라인 첨부 복구](architecture.ko-kr.md#오프라인-첨부-복구)를 참고합니다.

네이티브 폴더 선택은 `WS /api/storage/recovery/picker/{token}`(접근 조건 미충족, 관리 실행기 미사용 또는 대기 작업 존재 시 코드 `1008`로 종료)으로 연결하며 `start`, `resume`, `cancel`을 받아 Workspace 변경 없이 `path`를 반환합니다.
