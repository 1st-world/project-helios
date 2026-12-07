언어: [English](api.md) | ***한국어***

[README](../../README.ko-kr.md) · [사용 가이드](usage.ko-kr.md) · [아키텍처와 저장 형식](architecture.ko-kr.md) · ***API***

# API 참조

Helios `0.6.0-alpha`의 주요 백엔드 계약입니다. README에 따라 로컬 서버를 실행하면 `/docs`에서 요청 본문과 현재 라우트 스키마를 볼 수 있습니다. 여기서는 실행 수명과 권한 규칙을 함께 설명합니다. 기본 서버에는 인증·사용자별 권한 분리가 없습니다.

## API 지원 범위

| 항목 | 현재 구현 |
| --- | --- |
| 생성 API | 리소스 또는 프로젝트 기준 주소의 `/openai/v1/responses`. 일반 답변·재생성·메모리 요약에 사용합니다. |
| 인증 | 리소스 API 키. Microsoft Entra ID 인증은 아직 구현하지 않았습니다. |
| 클라이언트 | Foundry endpoint를 지정한 OpenAI Python SDK. `model`에는 Deployment 이름을 보냅니다. |
| 모델·입력 | 해당 API와 전송하는 입력 형식·지시문을 지원하는 Deployment가 대상입니다. |
| 다른 API | Chat Completions·Anthropic Messages 호출이나 자동 API 전환은 제공하지 않습니다. |

Microsoft Foundry에는 OpenAI 이외의 모델도 있습니다. Helios는 모델명으로 제조사·용량·지원 기능을 판별하지 않으며, 위 호출 계약을 지원하는지를 기준으로 사용합니다. Foundry의 모든 모델과 입력 조합에 대한 실제 호환성을 검증한 것은 아닙니다.

Microsoft의 [v1 API와 모델 지원 안내](https://learn.microsoft.com/en-us/azure/foundry/openai/api-version-lifecycle#model-support)는 Responses와 다른 v1 API의 지원을 구분합니다. 리소스·Deployment의 Responses 지원과 입력 조건은 [Microsoft Responses 안내](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/responses)를 확인합니다. Provider 문서의 모델별 조건을 앱 전체의 공통 제한으로 적용하지 않습니다.

## Endpoint 처리

프로필의 Endpoint는 리소스 루트 또는 Foundry 프로젝트의 API 기준 주소입니다. 인증 정보, 쿼리, 프래그먼트가 없는 `https://` URL과 인쇄 가능한 ASCII 문자로 구성된 비어 있지 않은 API 키를 사용합니다. 로컬 검증을 통과하지 못한 기존 프로필은 미설정으로 표시되며 계속 편집할 수 있습니다. 프로필 저장 요청의 검증 오류에는 제출한 값을 담지 않습니다.

Provider 요청은 환경 변수의 프록시 설정을 거치지 않고 검증한 주소로 HTTPS 연결을 맺습니다. 확인된 주소 중 루프백, 링크-로컬, 미지정 또는 멀티캐스트 주소가 있으면 요청을 거절합니다. TLS는 설정한 호스트 이름을 검증합니다. 클라이언트는 리다이렉트 응답을 오류로 처리합니다.

[AIService](../../services/ai_service.py)는 앞뒤 공백과 끝의 `/`를 정리한 뒤, 경로가 `/openai/v1`으로 끝나면 이를 유지하고 그렇지 않으면 `/openai/v1/`을 붙입니다. OpenAI SDK는 그 기준 주소 아래의 `responses`로 요청하며, 프로젝트 Endpoint의 `/api/projects/<project-name>` 경로를 유지합니다.

프로젝트 Endpoint의 조합 예시는 다음과 같습니다.

```text
Endpoint: https://your-resource.services.ai.azure.com/api/projects/your-project
SDK base: https://your-resource.services.ai.azure.com/api/projects/your-project/openai/v1/
POST:     https://your-resource.services.ai.azure.com/api/projects/your-project/openai/v1/responses
```

Microsoft의 [Foundry REST 참조](https://learn.microsoft.com/en-us/rest/api/microsoft-foundry/aiproject)는 프로젝트 Endpoint와 `{endpoint}/openai/v1/responses` 경로를 명시합니다. 프로젝트 Endpoint를 일괄적으로 관리 전용 주소로 분류하지 않습니다. 개별 `/responses` 주소나 쿼리 매개변수를 붙인 호출 URL 대신 API 기준 주소를 입력하며, 실제 요청의 인증·모델·입력 지원 여부는 해당 배포에 따라 확인합니다.

## 저장소 진단 API

### 로컬 저장 공간 집계

`GET /api/storage/usage`는 Helios를 실행하는 컴퓨터에서 [앱이 관리하는 파일](architecture.ko-kr.md#저장-공간-사용량)의 크기를 집계합니다. 호스트가 `localhost` 또는 `127.0.0.1`이면 집계하고, 그 외에는 HTTP `403`을 반환합니다. 집계 중에 다시 요청하면 HTTP `409`와 `detail.code: "storage_usage_in_progress"`를 반환합니다.

응답에는 UTC 기준의 `measured_at`, `total_bytes`, `complete`, `categories`가 들어갑니다. 항목별로 `id`, 집계한 바이트 수 `bytes`, 파일 수 `files`, 집계하지 못한 항목 수 `skipped`를 제공합니다. `skipped`의 한 건은 개별 파일이나 집계할 수 없었던 경로 전체에 해당할 수 있습니다. `complete`가 `false`이면 합계는 집계된 파일만 포함합니다. 응답에 파일 경로는 포함되지 않으며 결과를 디스크에 저장하지 않습니다.

### 캐시 파일 조회

`GET /api/storage/cache`는 `tokenizer`, `basic`, `deep`, `recovery-preview`, `recovery-copy`, `tokenizer-staging`, `maintenance-staging` 항목을 `items`에 반환합니다. 요청은 루프백에서 보내고 호스트는 `localhost` 또는 `127.0.0.1`이어야 합니다. 항목마다 `id`와 `state`가 있고, 파일 크기를 확인할 수 있으면 `size_bytes`도 포함됩니다. 상태는 `available`, `damaged`, `empty`, `busy`, `unavailable`, `protected` 중 하나입니다. 저장된 복구 결과 파일은 재시작 뒤에도 복구 절차를 이어갈 수 있도록 보호합니다.

삭제 가능한 토크나이저 항목은 [어휘 파일 삭제](#토크나이저-어휘-파일-삭제)에 필요한 `revision`을 반환합니다. 유효한 검사 항목은 `finished_at`과 `result_id`를 반환합니다. 읽을 수 있지만 손상된 기본·심층 검사 결과는 [검사 결과 삭제](#저장된-검사-결과-삭제)에 필요한 `revision`을 반환합니다. 안전하게 검토할 수 없는 파일은 `unavailable`입니다.

삭제 가능한 임시 파일 그룹은 파일 수 `files`와 `revision`을 반환합니다. `scope`를 `tokenizer` 또는 `maintenance`로 지정하고 `X-Helios-Maintenance: remove-cache-staging` 헤더를 붙여 같은 로컬 호스트에 `DELETE /api/storage/cache/staging/{scope}?revision=<revision>`을 보냅니다. 확인한 그룹을 삭제했거나 이미 없으면 HTTP `204`를 반환합니다. 쓰기 작업이 진행 중이거나 파일이 바뀌었거나 안전하게 처리할 수 없으면 HTTP `409`, 삭제에 실패하면 HTTP `500`을 반환합니다. 일부 파일만 삭제됐다면 다시 조회해 남은 파일을 확인합니다. Helios 전용 이름으로 식별할 수 있고, 쓰기 잠금을 확보할 수 있는 임시 파일만 대상으로 합니다.

### 마이그레이션 백업 조회 및 삭제

`GET /api/storage/backups`는 설정·프로필 파일과 같은 폴더에서 Helios의 마이그레이션 백업 이름 규칙에 맞는 파일을 조회합니다. 각 항목에는 `registry`(`settings` 또는 `profiles`), `name`, `size_bytes`, UTC 기준의 `modified_at`, `protected`, 파일 식별용 `revision`이 들어갑니다. `incomplete`에는 백업을 모두 확인할 수 없었던 대상이 나옵니다. 목록은 파일 속성을 기준으로 작성합니다.

`X-Helios-Maintenance: remove-migration-backups` 헤더와 `{"items":[{"registry":"settings","name":"<확인한 이름>","revision":"<확인한 revision>"}]}` 본문을 붙여 `POST /api/storage/backups/remove`를 보냅니다. 한 요청에서 서로 다른 백업을 최대 100개 지정할 수 있습니다. 두 API 모두 루프백에서 보내고 호스트는 `localhost` 또는 `127.0.0.1`이어야 합니다. 접근 조건을 충족하지 못하면 HTTP `403`을, 대기 중인 관리형 유지보수 작업이 있으면 삭제 요청에 HTTP `409`를 반환합니다.

선택한 파일별 `outcome`은 `removed`, `missing`, `changed`, `protected`, `unavailable`, `failed` 중 하나입니다. Helios는 설정 또는 프로필 저장과 동일한 잠금을 사용하여 파일이 바뀌었는지와 현재 참조를 재확인합니다. 현재 파일에서 참조하거나 다음 마이그레이션에 필요한 백업은 보호합니다. 삭제 대상은 설정·프로필 파일 옆에 있는 이름 규칙에 맞는 백업으로 한정합니다.

### 오래된 대화 조회 및 삭제

`GET /api/storage/conversations?updated_before=<시각>`은 마지막 저장 시각이 지정한 기준보다 이른 대화를 오래된 순서로 조회합니다. 기준 시각에는 시간대 정보가 필요합니다. `offset`의 기본값은 `0`이고 `limit`의 기본값은 `50`, 최댓값은 `100`입니다. 응답에는 UTC로 변환한 기준 시각, `total`, `next_offset`, `items`가 들어갑니다. 각 항목에는 `id`, `title`, `updated_at`과 `state`(`available`, `protected`, `unavailable` 중 하나)가 들어갑니다. 삭제할 수 있는 항목은 `size_bytes`와 `revision`을, 요청·Workspace 작업·메모리 갱신·미완료 작업 또는 작업 상태 확인 실패로 보호된 항목은 `reason`을 반환합니다.

`X-Helios-Maintenance: remove-conversations` 헤더와 `{"updated_before":"2026-01-01T00:00:00Z","items":[{"id":"<대화 ID>","revision":"<확인한 revision>"}]}` 본문을 붙여 `POST /api/storage/conversations/remove`를 보냅니다. 두 API 모두 루프백에서 보내고 호스트는 `localhost` 또는 `127.0.0.1`이어야 합니다. 한 번에 서로 다른 대화를 최대 100개까지 지정할 수 있으며, 대기 중인 관리형 유지보수 작업이 있으면 삭제 요청에 HTTP `409`를 반환합니다.

선택한 대화별 `outcome`은 `removed`, `missing`, `changed`, `protected`, `unavailable`, `failed` 중 하나입니다. Helios는 삭제 직전에 기준 시각, 진행 중인 작업, 대화 파일의 변경 여부를 재확인합니다. 표시하는 크기는 대화 파일 자체의 크기입니다. 기존 대화 삭제 흐름을 사용해 첨부 사본 참조를 해제하고, 기록된 사용량과 실행 기록은 보존합니다.

### 첨부 사본 조회 및 삭제

`GET /api/storage/attachments`는 첨부 저장소에 실제 파일이 있고 매니페스트에 등록된 사본을 조회합니다. 결과에는 `items`, `total`, `next_offset`이 들어갑니다. `offset`(기본값 `0`)과 `limit`(기본값 `50`, 최댓값 `100`)을 사용하면 오래된 순서로 조회할 수 있습니다. 항목마다 `attachment_id`, 표시 파일명, `created_at`, `state`를 제공합니다. 파일 크기를 확인할 수 있으면 `size_bytes`가, 삭제할 수 있으면 `revision`이 들어갑니다. 보호되거나 검증할 수 없는 항목에는 `reason`이 포함됩니다. 삭제를 기록한 뒤에도 파일이 남아 있으면 `pending_removal: true`로 표시합니다.

`X-Helios-Maintenance: remove-attachment-copies` 헤더와 `{"items":[{"attachment_id":"<업로드 UUID>","revision":"<확인한 revision>"}]}` 본문을 붙여 `POST /api/storage/attachments/remove`를 보냅니다. 두 API 모두 루프백에서 보내고 호스트는 `localhost` 또는 `127.0.0.1`이어야 합니다. 한 번에 서로 다른 사본을 최대 100개까지 지정할 수 있습니다. 삭제 직전에 저장소, 파일 변경 여부, 현재 참조를 다시 확인합니다. 참조가 없는 사본은 업로드 유예 기간에도 삭제할 수 있습니다. 사본별 결과는 `removed`, `missing`, `changed`, `protected`, `unavailable`, `failed`, `pending_removal` 중 하나입니다. `pending_removal`은 매니페스트에 삭제를 기록했으며 기존 정리 기능이 실제 파일 삭제를 재시도한다는 뜻입니다.

매니페스트를 안전하게 읽을 수 없거나 지원하지 않는 형식이면 `attachment_storage_unavailable`을 반환합니다. 대기 중인 관리형 유지보수 작업이 있으면 삭제 요청에 HTTP `409`를 반환합니다.

### 기본 검사 실행

본문 없이 `POST /api/storage/diagnostics`를 보내면 서버의 설정·프로필 파일, 대화, 개별 SQLite 데이터베이스를 읽기 전용으로 검사하고 결과를 별도 파일에 저장합니다. 저널 보조 파일이 있거나 WAL 모드인 데이터베이스는 검사를 보류합니다. 검사 중에 같은 요청이 들어오면 HTTP `409`와 `detail.code: "storage_check_in_progress"`를 반환합니다.

응답에는 검사 결과와 `id`, `finished_at`, `saved`가 들어갑니다. 파일 저장에 실패하면 `saved`가 `false`가 되며 새 검사 결과는 응답에 포함됩니다.

### 심층 검사 예약

`localhost` 또는 `127.0.0.1`에 `X-Helios-Maintenance: deep-check` 헤더를 붙여 `POST /api/storage/maintenance`를 보냅니다. 관리 실행기로 시작한 서버는 종료 전에 HTTP `202`와 작업의 `id`, `status: "pending"`을 반환합니다. 호스트나 헤더 조건을 충족하지 않으면 HTTP `403`을, 관리 실행기로 시작하지 않았거나 이미 대기 중인 작업이 있으면 HTTP `409`를 반환합니다. 검사 경로는 서버에 설정된 경로를 사용합니다.

### 저장된 결과 조회

`GET /api/storage/maintenance`는 관리 실행기를 통한 심층 검사 지원 여부를 `available`에, 최신 기본 검사 결과를 `basic`에, 대기 중인 심층 검사 또는 그 최신 결과를 `job`에 반환합니다. 저장된 결과에는 `id`, `status`, `finished_at`과 함께 완료 시 `report`, 실패 시 `message`가 들어갑니다. 루프백 요청에는 `recovery_preview`와 `recovery_copy`로 해당 복구 상태도 반환합니다. 유효한 결과가 없는 필드는 `null`입니다.

두 검사 결과에는 `scope`(`basic` 또는 `deep`), `complete`, `problems`·`review`·`deferred` 건수를 담은 `summary`가 들어갑니다. `findings`의 각 항목은 상대 경로 `path`와 `status`, `code`, `message`를 담습니다. `omitted_findings`는 처음 50건 이후 응답에서 생략한 문제·보류·검토 항목 수입니다. 새 결과의 `has_attachment_recovery_candidates`는 생략된 항목을 포함한 전체 결과에서 첨부 복구 대상이 있는지 나타냅니다. 이전 결과에는 이 필드가 없을 수 있습니다. 보류된 검사가 있으면 `complete`는 `false`입니다. 오프라인 검사 범위는 [독립 실행 진단](architecture.ko-kr.md#독립-실행-진단)을 참고하세요.

### 저장된 검사 결과 삭제

`DELETE /api/storage/diagnostics/results/{scope}?result_id=<UUID>`에 `scope`를 `basic` 또는 `deep`으로 지정하고 저장된 결과의 `id`를 전달합니다. 요청은 루프백에서 보내야 하며, 호스트는 `localhost` 또는 `127.0.0.1`이어야 합니다. `X-Helios-Maintenance: remove-check-result` 헤더가 필요합니다. 이 조건을 충족하지 못하면 HTTP `403`을 반환합니다.

캐시 조회에서 `damaged`로 표시된 결과는 쿼리 매개변수로 `revision=<revision>`만 보냅니다. Helios는 당시 확인한 파일을 지금도 읽을 수 있고, 같은 파일이 여전히 손상 상태인지 확인합니다.

지정한 결과를 삭제했거나 해당 파일이 이미 없으면 HTTP `204`를 반환합니다. 저장된 결과가 바뀌었거나 검증할 수 없으면 `storage_check_result_changed`를, 검사·삭제·관리형 유지보수 작업이 진행 중이면 `storage_maintenance_in_progress`를 담은 HTTP `409`를 반환합니다. 파일을 안전하게 삭제할 수 없으면 HTTP `500`을 반환합니다. 선택한 진단 결과 파일만 삭제하며 재시작은 필요하지 않습니다.

### 첨부 복구 미리보기

`localhost` 또는 `127.0.0.1`에 `X-Helios-Maintenance: recovery-preview` 헤더와 `backup_path`가 포함된 JSON 본문을 붙여 `POST /api/storage/recovery/preview`를 보냅니다. 서버에서 접근 가능한 기존 백업 폴더의 절대 경로를 지정합니다. 백업 폴더는 현재 저장소와 달라야 합니다. 관리 실행기로 시작한 서버는 HTTP `202`와 작업의 `id`, `status: "pending"`을 반환합니다. 실행기는 워커가 정상 종료된 뒤 백업을 검증하고 같은 포트에 서버를 다시 띄웁니다. 심층 검사와 복구 미리보기는 한 번에 하나만 예약할 수 있습니다. 잘못된 폴더에는 HTTP `400`, 호스트나 헤더 조건을 충족하지 못하면 `403`, 관리 실행기를 사용할 수 없거나 이미 대기 중인 오프라인 작업이 있으면 `409`를 반환합니다.

`GET /api/storage/recovery/preview`는 `available`과 `job`을 반환합니다. 대기 중인 작업에는 `id`와 `status`가 들어갑니다. 작업이 끝나면 `finished_at`과 함께 완료 시 `report`를, 실패 시 `code`와 `message`를 반환합니다. 완료한 미리보기에는 검증된 복원 항목과 적용에 필요한 확인 데이터가 있는지 나타내는 `can_apply`도 포함합니다. 적용 기능이 추가되기 전에 저장한 미리보기도 조회할 수 있습니다. 보고서에는 검증된 항목과 미해결 항목의 합계인 `verified`와 `unresolved`, 최대 50개의 첨부 항목, 생략된 항목 수인 `omitted_attachments`가 들어갑니다. 각 항목에는 사본의 상대 `path`, 원본의 `problem`, `backup` 상태와 매니페스트의 `size_bytes`가 들어갑니다. 유효한 결과가 없으면 `job`은 `null`입니다.

선택한 폴더가 저장된 미리보기의 백업과 일치하는지 확인하려면 루프백 주소에 `X-Helios-Maintenance: recovery-preview-backup` 헤더와 `preview_id`, `backup_path`를 보내 `POST /api/storage/recovery/preview/backup`을 호출합니다. 일치하면 HTTP `204`를 반환합니다. 이 확인에는 관리 실행기가 필요하며 유지보수 작업을 예약하지 않습니다.

저장된 미리보기는 복구 작업을 위한 임시 상태입니다. 사본 생성 성공 기록을 저장했거나 더 최근의 완전한 심층 검사에서 첨부 손상이 없다고 확인해 미리보기를 정리한 뒤에는 해당 미리보기를 조회하거나 적용할 수 없습니다.

### 복구 사본 만들기

미리보기를 검토한 뒤 루프백 주소에 `X-Helios-Maintenance: recovery-apply` 헤더를 붙여 `POST /api/storage/recovery/apply`를 보냅니다. JSON 본문에는 최신 완료 미리보기의 `preview_id`, 미리보기에서 선택한 `backup_path`, 두 입력 폴더 바깥에 있는 기존 폴더의 절대 경로 `output_dir`를 지정합니다. 예약하면 HTTP `202`와 새 작업 ID를 반환합니다. 잘못된 폴더에는 HTTP `400`, 호스트나 헤더 조건을 충족하지 못하면 `403`을 반환합니다. 관리 실행기를 사용할 수 없거나 이미 대기 중인 작업이 있을 때, 미리보기가 유효하지 않거나 백업 폴더가 다를 때, 복원할 항목이 없거나 같은 미리보기와 위치의 복구 폴더가 이미 있을 때는 `409`를 반환합니다.

서버가 종료되면 실행기가 미리보기 당시의 첨부 복구 입력과 결과 폴더를 다시 확인합니다. 복구 계획이 바뀌었으면 새로 미리보기를 실행합니다. 복구가 성공하면 검증한 `helios-recovered-<하이픈을 뺀 미리보기 UUID>` 폴더를 만들고, 원래 저장소를 사용하는 서버를 다시 띄웁니다. 루프백 주소로 `GET /api/storage/recovery/apply`를 호출하면 미리보기와 같은 상태 구조를 반환합니다. 완료 보고서에는 `preview_id`, 생성된 폴더 경로 `output`, 복원된 첨부와 미해결 첨부의 수인 `restored`와 `unresolved`, 심층 검사 형식의 `diagnostics`가 들어갑니다. 저장소 사본의 범위는 [오프라인 첨부 복구](architecture.ko-kr.md#오프라인-첨부-복구)를 참고하세요.

Storage의 네이티브 폴더 선택은 `/api/storage/recovery/picker/{token}`을 사용합니다. 탭에서 생성한 UUID로 루프백의 동일 출처 WebSocket에 연결합니다. `{"action":"start"}`로 선택창을 열고 `{"action":"cancel"}`로 선택을 취소합니다. 호스트 선택창이 선택한 `path`를 반환하며 Workspace 선택은 그대로 유지됩니다.

## 대화별 모델 선택 API

대화 JSON은 다음 응답에 사용할 `profile_id`와 독립적인 `profile_revision`을 저장합니다. 자격 증명과 연결 설정은 프로필 저장소에서 공유하며 대화에 복제하지 않습니다. 새 대화는 생성 시점의 활성 프로필을 초깃값으로 저장합니다. 이후 활성 프로필 변경은 기존 선택에 영향을 주지 않습니다. 모델 선택 저장은 본문 `version`·메모리·Workspace·메시지·대화 정렬 시각을 바꾸지 않습니다.

대화 목록·상세 조회와 `GET /api/conversations/{id}/profile`은 `profile_id`, `profile_revision`, `profile_available`을 반환합니다. `PATCH /api/conversations/{id}/profile`에 `{"profile_id":"<profile ID>","expected_profile_revision":0}`을 보내 선택을 저장합니다. 선택이 달라지면 갱신 번호가 증가하며 같은 값 저장은 유지합니다. 오래된 갱신 번호는 `409 conversation_profile_changed`, 존재하지 않는 프로필은 `404`입니다. 저장 실패는 이전 선택을 유지합니다.

기존 대화에서 `POST /api/chat`의 `profile_id`를 생략하면 저장된 선택을 사용합니다. 명시하면 해당 요청과 이후 응답의 선택으로 저장하며, 다른 대화나 전역 활성 프로필은 바꾸지 않습니다. 선택적인 `expected_profile_revision`은 다른 탭이 바꾼 모델로 전송하거나 오래된 선택으로 덮어쓰는 일을 제출 전에 막습니다. 새 대화에서 명시한 모델은 최초 선택으로 저장하고, 준비 실패 후 같은 초안을 재시도해도 그 선택을 유지합니다. 중복 전송·Paused 상태로 거절된 전송은 선택을 바꾸지 않습니다.

선택 필드가 없는 이전 대화는 목록·상세·선택 조회 또는 요청 시 마지막으로 확인 가능한 응답의 프로필로 한 번 초기화합니다. 도구 답변은 실행 기록의 프로필을 확인합니다. 응답에서 확인할 수 없으면 현재 활성 프로필을 초깃값으로 저장합니다. 삭제된 프로필의 기록이 있으면 그 ID를 유지하고 `profile_available: false`로 알립니다. 선택이 없거나 사용할 수 없을 때는 자동 대체 없이 `409 conversation_profile_unavailable`로 전송을 거절합니다.

진행 중이거나 Paused인 실행의 다음 응답용 선택도 API로 변경할 수 있습니다. 이미 시작한 요청과 일회성 복구는 준비 당시 프로필을 유지하며 새 선택을 덮어쓰지 않습니다. Resume는 기본적으로 현재 실행 구간의 모델을 유지하고, 명시적인 모델 전환 요청만 새 프로필을 사용합니다. Composer는 대화별 선택을 저장하고, Connections의 기본값은 새 채팅을 초기화합니다. Paused 상태에서도 Composer에서 대화별 모델 선택을 저장할 수 있으며, 선택만으로 실행하지 않습니다. Resume 확인창은 현재 모델과 대상 모델·연결 호스트, 인계 범위와 누적 비용을 설명합니다. 확인 전후로 저장된 선택을 다시 조회하고 승인한 프로필 설정이 달라졌으면 재확인을 요구합니다. 취소하면 새 선택과 기존 Paused 지점을 모두 유지합니다. Connections의 기본값 변경도 가능합니다.

## 컨텍스트 사용량 추정 API

### 초안 및 재개 입력 미리보기

`POST /api/context/estimate`에는 `profile_id`, `workspace_revision`, `workspace_session_id`가 필요합니다. 저장된 대화에는 `conversation_id`도 보냅니다. 초안에는 `prompt`와 `attachment_sources`를 선택적으로 보냅니다. 응답은 `estimated_input_tokens`, `declared_model_input_limit`, `scope`(`draft` 또는 `resume`)를 반환합니다. 미리보기는 적용 가능한 저장 요약을 사용할 수 있으며 Provider를 호출하지 않습니다.

일시 중지된 대화에서는 저장된 체크포인트와 요청한 프로필을 사용합니다. 특정 체크포인트를 지정하려면 `paused_run_id`를 보냅니다. 미리보기는 Resume과 같은 Workspace 근거 및 명시적 입력을 검증합니다. 체크포인트 ID가 오래되었거나 근거를 확인할 수 없는 등 충돌이 발생하면 HTTP `409`를 반환합니다. 미리보기는 체크포인트를 보존합니다.

같은 모델의 미리보기에는 현재 실행 구간의 저장된 모델 출력과 완료한 도구 결과가 포함됩니다. `pending_tool_results: true`는 대기 중인 도구의 결과가 다음 모델 호출에 추가될 수 있다는 뜻입니다. 모델을 바꾸면 첫 인계 호출의 입력을 추정하고 `pending_tool_results: false`를 반환합니다.

### 표시용 입력 한도 계산

`declared_model_input_limit`은 **Context usage** 비율의 분모입니다. 서버는 다음 두 한도를 모두 구할 수 있으면 더 작은 값을 사용합니다.

- `model_max_input_tokens`는 선언된 입력 한도입니다.
- `model_context_window`가 있고 출력 여유를 알 수 있으면 `max(0, 컨텍스트 창 크기 − 출력 여유)`를 입력 한도로 사용합니다.

출력 여유는 `context_output_reserve`, `output_token_limit`, `declared_model_max_output_tokens` 중 설정된 최솟값입니다. 같은 모델로 재개할 때는 실행에 저장된 적용 출력 상한과 `declared_model_max_output_tokens`를 비교합니다.

계산할 수 있는 값이 하나면 해당 값을 반환하고, 둘 다 구할 수 없으면 `null`을 반환합니다. 컨텍스트 창 크기만 있으면 `null`입니다. 한도가 0이면 입력에 사용할 공간이 없다는 뜻입니다. Settings와 전송 전 검사도 같은 선언 한도를 사용합니다. 전송 허용 여부는 보존된 레거시 한도를 포함한 선택된 입력 예산에 따릅니다. 메모리 계획에는 요약의 출력 여유 정책을 적용합니다.

### 실행 중 입력 추정치 받기

실행 중 답변 호출의 추정치를 받으려면 `POST /api/chat` 또는 `POST /api/work-runs/{run_id}/resume`에 `report_input_context: true`를 보냅니다. `call_context` 이벤트는 제출한 입력의 `call_id`, `estimated_input_tokens`(추정 실패 시 `null`), `declared_model_input_limit`을 담습니다. 같은 `call_id`를 가진 `usage` 또는 `work_usage` 이벤트의 `usage.input_tokens`가 해당 호출의 보고값입니다. Work tools의 후속 호출마다 별도의 호출 ID와 추정치가 있습니다. 이 옵션은 추정치 보고 여부만 제어합니다.

## 토큰 추정 어휘 파일 API

`GET /api/settings/tokenizer`는 `state`(`ready`, `missing`, `invalid`, `installing` 중 하나)와 `can_install`을 반환합니다. 네트워크에 접속하지 않고 로컬 파일을 확인합니다. 설치하려면 루프백에서 `localhost` 또는 `127.0.0.1`에 `X-Helios-Tokenizer: install` 헤더를 붙여 본문 없이 `POST /api/settings/tokenizer`를 보냅니다. Helios는 지정된 공개 파일을 내려받아 검증한 뒤 로컬 사본을 교체하고 새 요청부터 사용합니다.

설치가 완료되면 HTTP `200`과 `state: "ready"`를 반환합니다. 앱에서 이미 다운로드가 진행 중이면 HTTP `202`와 `state: "installing"`을 반환합니다. 상태를 다시 조회해 결과를 확인할 수 있습니다. 호스트·접속 주소·헤더 조건을 충족하지 못하면 HTTP `403`, 다른 캐시 작업이 쓰기 잠금을 사용 중이거나 삭제 중이면 HTTP `409`, 다운로드 또는 무결성 검증에 실패하면 HTTP `502`, 로컬 저장이나 로드에 실패하면 HTTP `500`을 반환합니다.

`installing` 상태의 응답에는 `download`가 포함됩니다. `phase`는 `downloading` 또는 `verifying`이며, `received_bytes`는 지금까지 받은 바이트 수입니다. `total_bytes`에는 다운로드 서버가 보낸 `Content-Length`를 사용하며, 전체 크기를 알 수 없으면 `null`입니다.

설치에 실패하고 어휘 파일을 여전히 사용할 수 없으면, 로컬 상태 조회에 `installation_error`가 포함됩니다. 서버는 다음 설치를 시도하거나, 삭제를 완료하거나, 재시작할 때 메시지를 지웁니다.

로컬 어휘 파일 없이 추정할 때 입력 정책과 메모리 정책은 `estimation_method`에 `"script_aware_heuristic_with_approximate_framing"`을 반환합니다. 폴백은 텍스트 토큰 수의 기준으로 `o200k_base`를 사용합니다. 이 방식의 `estimate_is_exact`와 `estimate_is_model_specific`은 모두 `false`입니다.

### 토크나이저 어휘 파일 삭제

루프백에서 `localhost` 또는 `127.0.0.1`에 `GET /api/storage/cache/tokenizer`를 보냅니다. 응답의 `state`는 `available`, `empty`, `busy`, `unavailable` 중 하나입니다. 삭제할 수 있는 파일은 `size_bytes`와 외부에서 해석할 필요가 없는 `revision`을 함께 반환합니다. 파일 속성만 확인하므로 손상된 사본도 조회할 수 있습니다. 앱이 관리하는 토크나이저 경로 밖의 파일이나 안전하게 처리할 수 없는 파일은 삭제 대상에서 제외합니다.

같은 로컬 호스트에 `X-Helios-Maintenance: remove-tokenizer` 헤더를 붙여 `DELETE /api/storage/cache/tokenizer?revision=<revision>`을 보냅니다. 확인한 파일을 삭제했거나 이미 없으면 HTTP `204`를 반환합니다. 파일이 바뀌었거나, 어휘 파일 작업이 진행 중이거나, 파일을 안전하게 처리할 수 없으면 각각 `tokenizer_cache_changed`, `tokenizer_cache_busy`, `tokenizer_cache_unavailable`을 담은 HTTP `409`를 반환합니다. 호스트·접속 주소·헤더 조건을 충족하지 못하면 HTTP `403`, 파일 삭제에 실패하면 HTTP `500`을 반환합니다. 다시 내려받기 전까지 새 요청에는 폴백을 사용합니다. 이미 어휘 파일로 추정을 시작한 요청은 완료될 때까지 같은 방식을 사용합니다.

## 메모리 정책 API

`POST /api/chat`에 `stream_preparation: true`를 보내면 답변 스트림에서 준비 이벤트를 받습니다. 답변 전 요약 호출을 제출하면 `phase: "summary_started"`인 `memory_preparation` 이벤트를 보냅니다. 이전 메시지가 있으면 `start.memory_source`가 선택한 입력을 `original_history`, `saved_summary`, `new_summary`로 표시합니다. 이후 원문 이력으로 전환하면 `phase: "ready"`와 갱신한 `source`를 담은 `memory_preparation` 이벤트를 보냅니다. 스트림을 연 뒤 준비 중에 발생한 오류는 `error` 이벤트에 `preparation_status`와 기존 형식의 `detail`을 담습니다. 옵션을 생략하면 준비 중 실패를 HTTP 오류로 받습니다.

동일 출처의 `/api/conversations/{conversation_id}/memory/updates` WebSocket은 연결 직후와 상태가 바뀔 때 현재 `phase`를 보냅니다. 첫 백그라운드 요약 호출을 시작하면 `updating`이 됩니다. `updated`는 요약이 저장됐음을, `not_updated`는 시작된 작업이 저장 없이 종료됐음을 뜻합니다. 종료 상태는 4.5초 뒤에 `idle`로 돌아갑니다.

`GET /api/context-policy`는 선택적으로 전달한 `profile_id`에 대해 저장된 적용 정책을 반환합니다. `POST /api/context-policy/preview`는 프로필 수정과 같은 컨텍스트 및 메모리 필드를 받습니다. 생략한 필드는 전달한 `profile_id`의 저장값을 유지하며, ID가 없으면 새 프로필의 기본값을 사용합니다. 두 응답 모두 저장한 앱 설정을 기준으로 입력·출력 제한의 출처와 메모리 생성 준비 상태를 알려 줍니다. 미리보기는 설정을 변경하지 않습니다.

`GET /api/settings`는 저장한 앱 선호값과 기본값을 반환합니다. `PUT /api/settings`는 엄격한 boolean인 `memory_generation_enabled`, `memory_use_saved_summaries`, `memory_background_enabled`를 받으며, `null`은 해당 기본값을 복원합니다. 이 선호값만으로 프로필의 Conversation memory 권한을 켜지는 않습니다. 원문 사용 모드는 저장된 요약과 다른 선호값을 보존하며 사용하지 않을 요약을 자동 생성하지 않습니다.

`summary_policy.state`는 생성 계획의 준비 상태입니다. 실제 적용되는 `use_saved_summaries`, `generation_enabled`, `background_enabled`는 별도 boolean이며 저장 메모리를 사용하는 데 새 생성용 용량 정보가 필요하지 않습니다. 백그라운드만 변경하면 백그라운드 작업을 철회하고 사전 생성은 허용합니다. 생성만 변경하면 새 요약 작업을 멈추고 이미 준비한 저장 메모리 입력은 허용합니다. 저장 요약 사용을 변경하면 아직 전송하지 않은 메모리 입력과 이후 도구 실행 동작의 권한을 철회합니다. 그 외 앱·고정 프로필 정책은 기존 검증을 유지하며, 저장에 성공한 뒤 새 정책을 공개합니다.

호환성을 위해 새 컨트롤 없이 `summary_trigger_tokens`를 `0`으로 변경하면 생성·저장 요약 사용을 끕니다. 새 컨트롤 없이 임곗값을 `0`에서 자동 또는 양수로 바꾸면 이전의 활성 동작을 복원합니다. 컨트롤을 명시하면 임곗값 `0`으로 생성을 멈춘 채 저장 요약 사용을 켤 수 있습니다. 임곗값을 생략하고 생성을 명시적으로 켜면 저장된 임곗값 `0`을 Automatic으로 전환합니다. `0`을 이행할 때는 새 호출 없이 생성·저장 요약 사용을 끕니다.

준비된 작업은 생성·백그라운드 변경 시 입력을 유지합니다. 메모리를 사용한 재개·모델 인계에는 현재 앱 정책과 관련 프로필의 저장 메모리 사용 권한이 필요합니다. 일회성 컨텍스트 복구는 해당 재시도만 명시적으로 허용하며 자동 백그라운드 요약을 예약하지 않습니다.

## 기록된 사용량 API

`GET /api/usage`와 `GET /api/usage/calls`는 로컬 호출 원장을 조회합니다. 두 경로 모두 `conversation_id`, `kind`, `start_date`, `end_date`로 필터링할 수 있습니다. 호출 시작 시각을 지정한 IANA `timezone`(기본값 `UTC`)의 날짜로 환산하고, 범위의 시작일과 종료일을 모두 포함합니다. 시작일이나 종료일을 지정하면 시작 시각을 알 수 없는 호출은 제외합니다.

### 사용량 집계 조회

`GET /api/usage`는 `totals`, 현지 날짜별 집계 `by_date`, 선택한 대화 또는 전체 원장의 변경 토큰 `revision`을 반환합니다. 알 수 없는 사용량, 누락된 비용, 불완전한 과거 기록 범위는 별도 필드로 표시합니다. 비용은 저장된 요금과 보고된 사용량을 기준으로 추정합니다.

### 호출 기록 조회

`GET /api/usage/calls`는 같은 조회 시점을 기준으로 최신순 목록 `calls`와 필터를 적용한 전체 건수 `total`을 반환합니다. `limit`의 기본값은 `100`이며 `1`부터 `200`까지 지정할 수 있습니다. `offset`의 기본값은 `0`이며, 마지막 기록을 넘으면 빈 목록과 함께 전체 건수를 반환합니다.

새 메모리 요약 호출에는 제출한 입력의 추정치를 `input_context.estimated_input_tokens`에 기록합니다. Provider가 입력 토큰 수를 보고하면 같은 호출 기록의 `usage.input_tokens`에 저장합니다. 응답 전, 백그라운드, 일회성 복구 요약에 같은 형식을 쓰며, 분할한 구간과 재시도에는 호출 ID를 각각 부여합니다. 로컬 계산에 실패해도 요약 호출은 진행하고 추정치는 `null`로 기록합니다.

호출 기록의 `input_context.declared_model_input_limit`은 [Context usage와 같은 선언 입력 한도 계산식](#표시용-입력-한도-계산)을 따릅니다. `memory_output_headroom`은 요약 계획에만 적용합니다. 따라서 컨텍스트 창 크기와 요약 전용 출력 여유로 요약을 실행한 경우에도 호출 기록의 선언 입력 한도는 `null`일 수 있습니다.

### 사용량 변경 알림 구독

같은 출처의 WebSocket `/api/usage/changes`에 `GET /api/usage`에서 받은 `revision`과 조회에 사용한 `conversation_id`(선택)를 전달합니다. 전달한 값이 현재 값과 다르면 서버가 연결 직후 현재 값을 보냅니다. 사용량이 바뀌면 서버는 같은 연결로 `{"revision":"…"}`을 보냅니다. 알림을 받으면 집계를 다시 조회합니다.

### 요약 호출 사용량 조회

`GET /api/usage/summaries`는 별도 요약 호출 저장소를 조회하며 `conversation_id`로 필터링할 수 있습니다. 다른 호출과 요약 호출을 함께 집계할 때는 중복 합산을 피할 수 있도록 `GET /api/usage`만 사용합니다.

## Workspace API

### 범위와 폴더 선택

`POST /api/workspace`로 폴더가 연결되지 않은 초안을 만듭니다. 저장된 대화의 현재 상태는 `GET /api/workspace?conversation_id=<id>`로 조회합니다. `include_entries=false`를 보내면 폴더 목록은 조회하지 않습니다. 응답의 `session_id`와 `revision`을 각각 `workspace_session_id`와 `workspace_revision`으로 폴더 변경, 미리보기, 채팅, [Workspace 첨부 검사](#파일-선택과-검사)에 보냅니다. 저장된 대화에는 `conversation_id`도 보냅니다. 초안의 식별자를 첫 채팅에 보내면 Workspace 연결을 대화에 저장합니다. 식별자를 생략하는 기존 요청은 별도의 임시 Workspace를 사용합니다.

폴더를 적용하기 전에 `POST /api/workspace/path-check`에 `{"path":"<폴더 절대 경로>"}`를 보내 확인할 수 있습니다. 유효한 폴더에는 HTTP `204`를, 경로에 문제가 있으면 오류와 함께 HTTP `400`을 반환합니다.

네이티브 폴더 선택은 클라이언트가 생성한 UUID로 동일 출처의 `WS /api/workspace/picker/{token}`에 연결합니다. `{"action":"start"}`로 Helios가 실행 중인 컴퓨터의 선택창을 엽니다. 현재 Workspace에서 시작하려면 `conversation_id` 또는 `workspace_session_id`를 함께 보냅니다. 같은 토큰으로 다시 연결한 뒤 `{"action":"resume"}`을 보내거나, `{"action":"cancel"}`로 선택을 중지할 수 있습니다. 폴더를 고르면 `status: "selected"`와 선택한 `path`를 반환합니다.

`PUT /api/workspace/root`에 범위 필드와 절대 경로 `path`를 보내 폴더를 적용합니다. `"path": null`을 보내면 연결을 해제합니다. `read_options`로 Workspace 제외 옵션도 갱신할 수 있습니다. 진행 중인 Workspace 작업이 끝난 뒤에 폴더를 변경합니다.

### 문맥과 파일 미리보기

다음 미리보기 API에 현재 Workspace 범위 필드를 보냅니다. 모델이나 MCP 프로세스를 호출하지 않고 로컬에서 실행합니다.

| 요청 | 결과 |
| --- | --- |
| `POST /api/workspace/context` | Workspace 바로 아래 항목의 제한된 개요를 `context`, `revision`, `session_id`로 반환합니다. |
| `POST /api/workspace/structure` | 지정한 폴더 구조를 `context`, `root`, `revision`, `session_id`로 반환합니다. `path`, `max_depth`, `max_entries`, `include_absolute_path`로 범위와 상세 수준을 선택합니다. |
| `POST /api/read-file` | `/`로 구분한 상대 경로 `path`를 받아 `path`와 UTF-8 `content`를 반환합니다. Workspace 제외 규칙과 보호 경로 정책, 현재 `attachment_max_text_bytes` 한도를 적용합니다. |

파일 미리보기는 제외 또는 보호 경로, 잘못된 UTF-8, 한도를 초과한 파일에 HTTP `400`을 반환합니다. 파일 시스템 권한이 없으면 HTTP `403`을, 파일이 없으면 HTTP `404`를 반환합니다.

Workspace가 연결되면 채팅에 제한된 개요가 자동으로 들어갑니다. `POST /api/chat`의 `workspace_structure`로 구조 미리보기와 같은 옵션을 지정해 폴더 구조를 추가할 수 있습니다. `workspace_structure: null`을 보내도 자동 개요는 포함됩니다.

## 프로젝트 탐색 API

[Workspace API](#workspace-api)로 폴더를 선택한 뒤 `POST /api/chat`에 `work_tools: ["explore_project"]`를 보내 읽기 전용 탐색을 활성화합니다.

### 대화별 도구 선택

Workspace 응답과 대화 상세는 `enabled` 배열과 독립적인 `revision`을 담은 `work_tools`를 반환합니다. 새 초안과 저장된 선택이 없는 이전 대화는 빈 배열로 시작합니다. `PUT /api/work-tools/selection`에 `workspace_revision`, `workspace_session_id`, `enabled`, `expected_revision`을 보내 선택을 저장합니다. 저장된 대화에는 `conversation_id`도 보냅니다. 지원하는 도구 ID는 `explore_project`이며, 켜려면 사용할 수 있는 Workspace가 필요합니다. 응답은 갱신된 `work_tools` 객체입니다. 선택을 저장해도 본문의 `version`과 대화 정렬 시각은 그대로 유지합니다. 초안의 선택은 첫 대화와 함께 저장합니다. 폴더나 **Automatic reading** 옵션을 바꾸면 저장된 선택이 해제됩니다.

Workspace 응답과 대화 상세에는 실제 도구 범위를 담은 `effective_work_tools` 배열도 있습니다. 각 항목은 도구 `id`, 적용 범위 `scope`, 그 도구를 필요로 하는 상위 도구 ID의 목록 `required_by`를 담습니다. 선택 갱신 시 `include_effective: true`를 보내면 `enabled`와 `revision` 외에 이 배열을 `effective`로 반환합니다.

브라우저에서 전송할 때는 `POST /api/chat`에 명시적인 `work_tools` 배열과 현재 `expected_work_tools_revision`을 보냅니다. 저장 또는 전송에 사용한 선택이 오래됐으면 `409 work_tools_changed`와 함께 `detail.work_tools` 및 `detail.effective_work_tools`로 현재 선택과 적용 범위를 반환합니다. 리비전을 생략하면 `work_tools`는 해당 요청에만 적용합니다. 기존 `explore_project` 불리언도 지원하며 두 형식을 함께 쓰면 같은 선택이어야 합니다. 둘 다 생략하면 일반 채팅으로 처리합니다.

도구 선택에서 ID의 순서는 무관하며 중복 ID는 허용하지 않습니다. 저장, 초안 추정, 전송 시 등록부에서 해석할 수 없는 선택은 `422 invalid_work_tools`를 반환합니다. 사용할 수 없게 된 저장 선택은 빈 `effective_work_tools` 배열과 함께 반환하므로 사용자가 다른 선택으로 바꿀 수 있습니다.

서버는 실행 전에 Workspace를 확인하고 요청의 도구 범위를 확정합니다. 도구 사용이 수락된 실행의 `start` 이벤트에는 계약 버전, 요청한 ID, 적용 범위를 담은 `work_tool_scope`가 포함됩니다. Resume과 모델 인계에는 저장된 실행 권한을 적용합니다.

아래는 한 요청에만 적용하는 API 예시입니다. 폴더 선택 응답에 나온 실제 `revision`과 `session_id`를 사용합니다.

```json
{"prompt":"이 프로젝트의 설정 로딩을 설명해 주세요.","work_tools":["explore_project"],"workspace_revision":1,"workspace_session_id":"<current session>","exploration_limits":null}
```

### 도구 프로토콜과 입력 정책

Explore 턴에는 `helios_project_list_files`, `helios_project_search_filename`, `helios_project_search_text`, `helios_project_read_file`을 등록합니다. 여러 함수 호출은 원래 순서대로 직렬 실행합니다. 같은 실행 구간의 후속 호출에는 모델 메시지·함수 호출·암호화된 reasoning 상태·해당 `call_id`의 원본 도구 결과를 재사용합니다. 공개 reasoning 요약은 작업 내역 화면에 표시하며 중간 응답 텍스트는 최종 답변과 분리합니다.

`helios_project_search_filename`은 선택적 `path` 범위와 그 하위 폴더에서 조건에 일치하는 파일 경로를 반환합니다. `helios_project_search_text`는 파일 본문에서 일치 항목을 모으고, `helios_project_read_file`은 요청한 시작 줄까지 로컬에서 이동합니다. `helios_project_read_file`로 디렉터리를 읽으려 하면 `file_required`를 반환합니다. 성공한 결과에는 반환 항목, 처리한 바이트 수, 누락 집계가 포함됩니다. 작업 또는 결과 한도로 중단되면 `complete`는 `false`이며, 같은 도구 세션에서 `next_cursor`로 이어갈 수 있습니다. 일부 결과에는 반환 항목이 0개일 수도 있습니다.

파일명 검색의 `match` 기본값인 `exact`는 대소문자를 구별해 전체 이름을 비교합니다. `contains`에서는 `filename`을 리터럴 부분 문자열로 보며, Unicode 정규화와 대소문자 변환을 적용해 비교합니다. `alternatives`에 최대 7개 검색어를 추가할 수 있습니다. 선택한 방식으로 검색어 중 하나라도 파일명과 일치하면 해당 경로를 한 번 반환합니다. 커서로 이어갈 때는 같은 조건을 사용합니다.

도구 인자는 직렬화한 UTF-8 JSON 기준 16 KiB로 제한합니다. 한도를 넘기면 원래 `call_id`의 도구 결과에 `mcp_argument_limit`를 반환합니다. 모델은 남은 실행 한도 안에서 인자를 줄여 다시 호출할 수 있습니다.

새 턴과 메모리 요약에는 저장된 최종 답변과 과거 도구 관찰 결과를 사용합니다. 관찰 결과에는 당시 Workspace의 폴더 이름, 실행 완료 시각, 출처 경로, 확인한 범위와 기록된 오류가 들어갑니다. 도구로 Workspace 파일을 새로 읽으려면 현재 턴에서 Explore project가 활성화되어 있어야 합니다.

입력 추정과 명시적 Block에는 함수 정의·탐색 지침·누적 도구 결과도 포함합니다. 진행 중 실행은 요약하지 않으며 입력 초과·Provider 실패 뒤 자동 축소나 재요청을 하지 않습니다. 탐색은 `store: false`와 `reasoning.encrypted_content` 요청을 사용합니다. reasoning 항목이 반환됐는데 재사용할 암호화 상태가 없으면 호환성 오류로 중지합니다. 실제 Foundry Deployment의 지원은 별도 확인이 필요하며 모든 조합을 검증한 것은 아닙니다. 함수 계약은 [OpenAI function calling 문서](https://developers.openai.com/api/docs/guides/function-calling)를 참고하되 Foundry 지원 보장으로 해석하지 않습니다.

`exploration_limits`의 세 값은 모두 기본 `null`입니다. `max_model_calls`는 탐색 응답 호출 수를, `elapsed_time_target_seconds`와 `cost_goal_usd`는 작업 사이에서 확인할 활성 실행 시간·알려진 추정 비용 목표를 지정합니다. 시간·비용 목표는 진행 중인 API 호출의 강제 deadline이나 청구 상한이 아니며, 비용 정보가 불완전한 비용 목표 실행은 추가 호출 전에 중지합니다. 초기·백그라운드 대화 메모리 요약은 기존 동의·정책과 별도 사용량을 유지하며 이 탐색 응답 호출 목표에 포함하지 않습니다. 도구 자원 한도나 모델 용량을 이 값으로 바꾸지 않습니다.

### 진행과 사용량

SSE의 `start`/최종 `done`에는 `run_id`가, `work_progress`에는 단계·도구 호출 ID가 포함됩니다. `work_usage`는 호출별 사용량, `run_usage`는 별도 집계입니다. 최종 `done`과 `GET /api/conversations/{id}`의 도구 답변에는 기존 실행·사용량 저장소에서 계산한 표시용 `response_metadata`가 포함됩니다. 이 응답 전체 집계를 Message의 단일 호출 필드에 저장하거나 사용량 원장에 다시 기록하지 않습니다. 실패 응답도 실행 참조와 알려진 집계를 제공하며 저장소를 확인할 수 없으면 unknown으로 남깁니다. 연결·가격·정책·읽기 범위는 시작 시 고정하며, 대화 변경·삭제·Workspace 변경과 사용한 메모리 동의 철회는 후속 실행과 답변 채택을 중지합니다. 첫 제출 전 메모리가 철회되면 원본 이력으로 준비할 수 있지만, 이미 그 요약을 사용한 실행은 원본으로 갈아 끼워 계속하지 않습니다.

긴 검색·읽기에서는 활성 `run_id`·`segment_id`·`response_id`·`call_id`에 대해 `phase: "tool_progress"`인 `work_progress` 이벤트를 보낼 수 있습니다. `progress` 객체의 `processed`는 해당 호출 안에서 증가하는 양수이며, `unit`은 파일명 검색의 경우 `files`, 본문 검색과 파일 읽기의 경우 `bytes`입니다. 커서로 이어갈 때는 새 호출로 집계합니다. 실시간 처리량은 총량 없이 스트림에서만 전달합니다. 모델에는 원래 도구 결과를 전달합니다.

실행 이력과 활동 API의 추가 `failure` 필드는 허용된 오류 코드·분류·단계·응답 상태, HTTP 상태, request ID와 retry-after만 저장·반환합니다. 오류 원문·응답 본문·자격 증명은 포함하지 않습니다. 상세 진단 저장에 실패해도 기존 종료 처리와 점유 해제는 유지하며, 해당 필드가 없는 이전 실행은 보존된 상태와 reason에 따라 표시합니다.

로컬 도구 세션 장애로 실행이 끝나면 SSE 오류의 `code`를 실행의 `reason`에 저장합니다. 도구 확인 전 연결 종료나 Windows Job Object 확보 실패 등 시작 단계의 실패는 `mcp_startup_failed`로 기록합니다. 시작과 호출의 시간 초과는 각각 `mcp_startup_timeout`과 `mcp_tool_timeout`으로 구분합니다. 도구 계약 불일치는 `mcp_tool_contract_changed`, 세션 준비 후 예기치 않은 연결 종료는 `mcp_server_exited`로 기록합니다. 그 밖의 로컬 도구 세션 장애는 `project_tool_unavailable`을 사용합니다.

전체 원장의 집계와 호출 이력은 [기록된 사용량 API](#기록된-사용량-api)를 참고합니다.

### 취소와 상태 보존

중지는 요청 취소·연결 종료로 처리하고 MCP 정리까지 Workspace 점유를 유지합니다. 재생성은 새 실행이며 성공한 최종 답변과 첨부 참조만 기존 분기를 교체합니다. 실패·취소는 이전 분기를 보존합니다. 종료 상태 저장도 실패하면 점유는 해제하고 저장 상태를 unavailable로 표시하며, 재시작 시 남은 미완료 실행은 interrupted로 복구합니다. 탐색의 컨텍스트 오류에는 불완전 실행을 재개하는 일회성 요약 receipt를 만들지 않습니다. 입력을 검토한 새 탐색이 필요합니다. 최종 대화 JSON 저장 실패로 채택되지 않은 completed 실행이 남을 수 있으며 자동 채택·재실행하지 않습니다.

### 일시 중지와 재개

`POST /api/work-runs/{run_id}/pause`는 `{ "conversation_id": "..." }`로 안전한 단계 경계에서의 일시 중지를 요청합니다. 스트림은 정리 완료 후 `paused` 이벤트로 끝나며 최종 답변은 `done`으로 끝납니다. `/resume`는 같은 본문에 `expected_conversation_version`을 요구하고 기존 run의 SSE를 이어 보냅니다. `/stop`은 활성 또는 일시 중지 실행에 명시적 취소를 저장하며 완료된 결과를 덮어쓰지 않습니다. Resume는 대화별 요청 슬롯과 원자적 체크포인트 소유권을 확인하므로 중복 호출을 시작하지 않습니다. 일시 중지된 대화의 `/api/chat`과 메시지 편집은 `409 work_run_paused`로 거절하고 기존 체크포인트를 유지합니다. 대화 조회·실행 이력의 `paused_run`은 페이지와 무관한 잠금 상태를 제공합니다.

재개용 입력은 `work_runs.sqlite3`의 별도 테이블에 보존하며 연결 자격 증명은 복제하지 않습니다. 재개할 때는 폴더 식별 정보와 제외 규칙을 제한된 메타데이터 목록과 별도로 확인합니다. 명시적으로 선택한 Workspace 파일과 업로드 원본은 SHA-256으로 검증합니다. 범위별 근거 검증을 도입하기 전에 작성된 체크포인트는 여전히 전체 목록이 일치해야 합니다.

일시 중지는 권한과 명시적으로 선택한 Workspace 파일을 확인한 뒤 단계 경계를 저장합니다. 두 검사 중 하나라도 실패하면 스트림 오류와 중단된 실행 기록에 `authority_changed`를 표시합니다. 파일 목록의 메타데이터가 달라지면 재개 시 저장된 개요와 완료한 도구 결과를 원래 범위에서 다시 확인합니다. 근거에 변화가 없으면 기존 구간을 이어갈 수 있습니다. 달라졌다면 현재 개요와 이전에 조회한 범위의 첫 페이지를 준비해 새 `refresh` 구간에서 재개할 수 있습니다. 모델을 바꿀 때도 같은 기준을 적용합니다. 원래 질문, 준비한 첨부, 실행 한도와 누적 사용량을 이어받고 갱신한 근거의 조회 범위를 함께 전달합니다. 교체된 구간의 모델 출력, 추론, 도구 결과와 커서는 갱신한 입력에 포함하지 않습니다.

미리보기에서 갱신한 근거로 입력을 추정하면 `workspace_refreshed: true`를 반환합니다. 새 구간을 시작할 때도 `start` 이벤트에 같은 필드를 포함합니다. 갱신은 차이를 확인한 경우에 시도합니다. 읽기 오류, 검사 중 파일 변경 또는 검사 한도 초과로 근거를 확인하지 못할 수 있습니다. 검사를 끝내지 못했거나 안전하게 갱신할 수 없으면 미리보기와 Resume은 Provider를 호출하지 않고 `409 resume_evidence_changed`를 반환하며 체크포인트를 보존합니다. 갱신한 입력이 차단 정책의 한도를 넘으면 Resume은 `413 resume_refresh_input_blocked`와 `detail.assessment`를 반환하고 체크포인트를 보존합니다. 첫 정상 응답이 새 구간을 확정합니다. 갱신 또는 인계 구간이 확정되기 전에 복구 가능한 오류가 발생하면 원본 체크포인트를 복원합니다.

재검사하거나 갱신한 Workspace 개요나 도구 결과에 접근 불가 항목이 있으면 조회 범위를 검증할 수 없습니다. `inaccessible_entry`, `inaccessible_file`처럼 누락 개수만 기록하는 값으로는 어느 경로가 빠졌는지 알 수 없습니다. Workspace 권한을 기록한 체크포인트는 루트에 접근할 수 없거나 활성 제외 규칙을 읽을 수 없을 때도 유지됩니다. 활성 제외 규칙의 변경 등 권한 불일치가 확인되면 Resume은 `409 resume_context_changed`를 반환하고 일시 중지한 실행을 종료합니다.

Workspace 체크포인트가 있는 Explore는 최초 실행과 재개한 실행 모두 모델 호출 전과 최종 답변 저장 전에 근거를 다시 확인합니다. 일부만 조회했다면 이어서 조회한 페이지를 포함해 기록된 범위 안에서 확인합니다. 변경을 확인하면 실행당 한 번 새 `refresh` 구간에서 자동으로 이어갈 수 있습니다. 서버는 `phase: "workspace_refreshed"`인 `work_progress` 이벤트에 새 구간과 실행 리비전, 현재 구간 목록을 보냅니다. 갱신한 입력에는 현재 개요와 이전에 조회한 범위의 첫 페이지를 담습니다. 기존 모델과 입력 한도, 누적 호출·시간·비용 한도를 적용합니다. 이전 작업 내역과 사용량은 실행 기록에 보존하며, 대체된 답변 후보는 최종 답변과 후속 대화에서 제외합니다.

근거 검사 실패, 저장된 입력 사용 불가, 자동 갱신 이후의 재변경은 모두 `resume_evidence_changed`로 알립니다. 스트림과 저장된 실행 기록의 `evidence_issue`에는 `saved_input_unavailable` 또는 `refresh_limit`가 포함될 수 있습니다. Work process는 이 값으로 새로고침 뒤에도 같은 안내를 표시합니다. 오류 원문은 실행 기록에 저장하지 않습니다.

모델 인계나 갱신 후 Resume이 새 구간을 확정하기 전에 근거 검사에서 막히면 원본 체크포인트를 보존합니다. 시작할 때 검증 가능한 체크포인트를 확보하지 못한 실행에는 자동 갱신을 적용할 수 없습니다. 소스 파일의 메타데이터를 보존한 변경이나 검사 후 편집은 감지하지 못할 수 있습니다. 새 MCP 세션에서 이전 커서는 `cursor_expired`로 거절합니다. 완료 시 마지막으로 확정된 갱신 결과와 이후 도구 결과를 커서 없이 보존해 후속 대화와 메모리 요약에 활용합니다.

재개 시 진행 상태, 지원되는 경우의 추론 요약, 사용량을 받는 대로 전송합니다. 도구를 요청한 중간 단계의 모델 메시지는 그 단계가 확정된 뒤 전송합니다. 최종 답변은 근거 검증과 대화 저장을 마친 뒤 전송합니다.

### 실행 구간과 모델 인계

실행 저장소 형식 `0.3`은 원래 프로필·정책을 실행 구간에 연결하고 모델 호출과 도구 결과의 Provider 식별자를 구간별로 구분하며, 전환 구간의 준비 입력을 별도 비공개 테이블에 보존합니다. 기존 `0.1`·`0.2` 자료는 원래 스냅샷·원문·사용량 연결을 유지하며 이전합니다. 체크포인트는 구간과 증가하는 일시 중지 revision에 연결하고 매 실행 claim은 소유권 revision을 갱신하므로 오래된 요청이 새 실행에 호출을 기록하거나 종료시키지 않습니다. 이전 체크포인트도 원래 실행에서 재개할 수 있습니다. 대화 메시지의 실행 참조 형식은 `0.1`을 유지합니다.

모델 전환을 위한 인계 자료는 원래 준비 입력, 완료된 공개 메시지, 원본 도구 결과·참조 범위와 미실행 요청을 구분해 구성합니다. 원래 입력에 포함된 이전 작업까지 reasoning 전체를 제외하고 Provider 전용 참조를 정규화하며, 원본 저장 기록은 바꾸지 않습니다. 지원하지 않는 참조나 누락된 결과는 조용히 제외하지 않고 인계 준비를 거절합니다. 자료 생성은 모델 호출·도구 실행·자동 요약·체크포인트 소비를 만들지 않습니다.

다른 모델로 이어가려면 대화의 프로필 선택을 먼저 저장한 뒤 `/resume`에 `target_profile_id`, `expected_profile_revision`, `expected_checkpoint_revision`, `expected_execution_revision`을 함께 전달합니다. 프로필 revision은 대화의 선택 API에서, 체크포인트·실행 revision은 Paused run 메타데이터에서 확인합니다. 기존 `conversation_id`·`expected_conversation_version`도 필요합니다. 새 모델의 연결·메모리 정책과 입력·출력 예산을 적용하고 도구 정의·인계 이력·첨부를 포함해 검사합니다. 원본 입력이 메모리를 사용했는데 대상 모델이 이를 허용하지 않으면 출발 지점을 보존한 채 거절합니다. 경고 모드는 경고를 제공하며 명시적 Block만 입력 추정으로 차단합니다. 실행 중 다음 응답용 모델 선택을 다시 바꾸어도 이미 시작한 구간의 모델은 바뀌지 않습니다. Work process는 모델 전환 여부와 관계없이 기존 단계 목록을 시간순으로 표시합니다. Model call을 펼치면 일반 응답과 같은 footer에서 실제 사용 모델·호출 시작 시각·사용량을 확인하고 Details로 토큰 내역을 펼칩니다. 전체 사용량에는 실패한 전환 시도도 포함합니다. 파일 결과 링크는 실행 구간을 함께 지정하므로 서로 다른 모델이 같은 Provider 응답·도구 ID를 반환해도 해당 결과를 엽니다.

전환은 새 모델의 첫 정상 출력과 허용된 도구 요청을 저장한 뒤 원자적으로 확정합니다. 이전 모델의 미실행 도구는 먼저 실행하지 않고 새 모델이 판단하게 합니다. 연결·검사 실패나 첫 정상 출력 전 중단은 출발 Paused 지점과 원래 만료 기한을 보존하며, 시도한 호출·비용·활성 시간은 누적합니다. 이때 모델을 자동으로 재호출하거나 이전 모델로 자동 실행하지 않습니다. 명시적 Stop·원본 권한 철회는 전환 준비와 출발 체크포인트를 모두 폐기합니다. 새 모델이 이미 완료한 작업이 있으면 이전 지점으로 되돌리지 않습니다. 최종 응답 메타데이터는 실제 마지막 모델과 구간별 이력을 제공합니다.

실행 활동의 `segment_id`는 구간별 도구 결과를 구분합니다. 응답·도구 ID가 겹치는 경우 `/evidence?response_id=...&call_id=...&segment_id=...`로 조회하며, 모호한 참조를 임의의 구간으로 연결하지 않습니다. 종료·만료·삭제 시 모든 구간의 비공개 입력과 추가 첨부 소유권을 해제하고 원문 기록과 사용량은 유지합니다.

연결 검증은 표시 이름을 제외한 실제 요청 설정을 비교합니다. 이름 변경 후에도 기존 체크포인트를 재개할 수 있으며, 해당 실행과 재개 호출의 기록에는 시작 당시 이름을 유지합니다. 이전 연결 검증 형식도 저장된 원래 이름으로 검증하되 자격 증명·모델·가격·권한 검사는 유지합니다.

### 요청 정리 상태

`GET /api/chat/status?conversation_id=<id>`는 해당 대화의 현재 요청 정리를 최대 10초 기다린 뒤 `conversation_id`와 `in_progress`를 반환합니다. 시작 이벤트 전의 새 채팅은 `workspace_session_id=<id>`로 조회해 초안이 채택된 대화를 찾을 수 있습니다. 정리 완료 이벤트를 기다리며 반복 폴링·Provider 호출·MCP 실행·폴더 조회를 하지 않습니다. 시간 초과 시에도 `in_progress: true`인 요청의 점유는 유지합니다. 취소나 재개를 실행하는 API가 아닙니다.

### 저장된 활동과 근거

`GET /api/conversations/{id}/work-runs`는 최신 실행 20개와 `next_before`를 반환하며 `before`로 이전 페이지를 조회합니다. `GET /api/conversations/{id}/work-runs/{run_id}?offset=0`는 모델 원문 없이 실행 정보·집계와 순서가 유지된 단계 30개·`next_offset`을 반환합니다. 두 응답의 실행 정보에는 현재 대화에서 검증된 `message_link.user_index`·`assistant_index`가 포함되며, 연결할 수 없는 위치는 `null`입니다. 새 실행은 질문의 위치·생성 시각·내용 체크섬을 내부에 기록해 질문 수정이나 분기 교체 후 잘못 연결되는 것을 방지합니다. 같은 경로의 `/evidence?response_id=...&call_id=...`는 해당 실행에 저장된 도구 결과 하나를 반환합니다. 모두 존재하는 소유 대화를 확인하고 임의 파일 경로나 다른 대화의 실행을 열지 않습니다. 이 조회는 Provider 요청이나 MCP 실행을 만들지 않습니다.

## Workspace 변경안 API

대화에 채택된 변경안은 실행 메타데이터에 `proposal_revision`을 표시합니다. 실행 목록·상세 조회에서도 검토 기록과 채택된 답변을 확인해 중단된 공개를 복구할 수 있습니다. `GET /api/conversations/{id}/work-runs/{run_id}/proposal`은 고정된 리비전, 상대 경로 `path`, `workspace_name`, `review_sha256`, 상태, 추가·삭제 줄 수를 반환합니다. `?revision=N`을 지정하면 해당 리비전의 전체 `hunks`를 함께 받습니다. 각 변경 구간에는 1부터 시작하는 `old_start_line`과 `new_start_line`, `old_line_count`와 `new_line_count`, 순서대로 정렬한 행이 들어 있습니다. 각 행은 `kind`(`context`, `removed`, `added`), 줄 끝을 뺀 `text`, `ending`(`lf`, `crlf`, `cr`, `none`)을 담습니다. 행의 본문은 데이터로 취급합니다.

`ready`는 원래 대화 분기와 대상이 검토 시점의 검사를 통과했다는 의미입니다. 대상이나 권한에 충돌이 있으면 `stale`, 로컬 검사를 완료할 수 없으면 `unavailable`, 원래 답변이 현재 분기에서 빠졌으면 `historical`을 반환합니다. 어느 상태에서도 저장된 diff는 같습니다. 초안이나 존재하지 않는 리비전은 `404`, 손상된 검토 기록은 `409 proposal_data_unavailable`을 반환합니다. 이 API는 Workspace 파일을 수정하거나 모델을 호출하지 않습니다. 모델의 변경안 생성과 Apply는 후속 작업입니다.

## 독립 첨부 API

### 파일 선택과 검사

네이티브 UI 선택은 `WS /api/attachments/picker/{token}`으로 연결합니다. 브라우저가 보낸 절대 경로를 읽지 않으며, 앱이 띄운 선택창에서 고른 파일만 기존 검사·저장 경로로 가져와 ID 참조를 반환합니다. 선택창의 시작 위치는 현재 대화 또는 Workspace 초안으로 결정합니다.

브라우저 Attach와 같은 준비 경로를 사용하는 백엔드 API를 제공합니다. `POST /api/attachments/uploads?filename=notes.txt`에 원본 바이트를 본문으로 보내면 앱이 발급한 UUID와 `reference`를 반환합니다. 파일명은 경로를 제외한 표시용 이름이며 서버의 절대 경로나 디렉터리를 받지 않습니다. 수신·검사는 기존 첨부 자원 제한을 적용하고 실패·취소된 업로드를 정리합니다.

`POST /api/attachments/inspect`와 `POST /api/chat`의 `attachment_sources`에 반환된 참조를 전달합니다.

```json
{"attachment_sources":[{"source":"upload","attachment_id":"<app-issued UUID>"}]}
```

Workspace 참조는 `{"source":"workspace","path":"notes.txt"}`이며 검사 결과에는 해당 Workspace의 revision과 session ID도 포함됩니다. 두 출처는 파일 개수·총 바이트 수·형식 처리 정책을 공유합니다. 기존 `paths` 검사와 `attachment_files`·`workspace_file`·`workspace_files` 채팅 필드도 유지하며, 이 필드에는 Workspace 선택이 필요합니다.

개별 파일에 대한 검사 오류는 `detail.source_index`를 포함할 수 있습니다. 검사 목록에서 0부터 시작하는 위치이며, 기존 `paths` 항목은 `attachment_sources`보다 먼저 셉니다.

### 업로드 사본 관리

`GET /api/attachments/uploads`는 보존 중인 사본 목록과 존재 여부를 반환합니다. `GET /api/attachments/uploads/{id}`는 사용할 수 있는 사본의 메타데이터를 반환합니다.

API 클라이언트도 작성 중인 선택을 보존하려면 `PUT /api/attachments/drafts/{UUID}`에 `{"attachment_ids":["<upload UUID>"]}`를 보내고 24시간 이내에 갱신합니다. 빈 목록은 해당 초안의 참조를 해제합니다. 선택적인 `released_attachment_ids`는 최초 등록이 서버에 도달하지 않은 제거 사본도 해제하며, 다른 소유자나 유지할 선택의 참조는 보호합니다. 참조 없는 새 업로드는 자동 정리 전에 24시간의 유예를 받습니다. 해제된 사본은 더 이상 사용하지 않으면 백그라운드에서 정리합니다. 초안 갱신 응답으로 해제 상태가 저장되었는지 확인할 수 있으며, 파일 삭제는 별도로 진행됩니다.

초안을 종료하려면 `{"attachment_ids":[],"close":true}`를 보냅니다. 필요한 경우 `released_attachment_ids`도 포함합니다. 종료 요청은 재시도할 수 있습니다. 종료 후 24시간 동안 같은 초안 ID의 갱신 요청은 `409 attachment_draft_closed`를 반환합니다. 새 초안에는 새 UUID를 사용합니다.

`DELETE /api/attachments/uploads/{id}`는 참조 없는 사본만 명시적으로 삭제합니다. 대화·초안·요청·유효한 재시도에서 사용 중이면 `409`, 삭제·유실된 ID를 읽으면 `410`을 반환합니다. UI에는 재사용 보관 목록이 없습니다.

### 채팅에서 첨부 사용

채팅은 현재 사용자 메시지에 직접 선택한 참조를 저장합니다. 재생성에서 `attachment_sources`를 생략하면 대상 메시지의 참조를 복원하며, 명시적으로 `[]`를 보내면 성공 시 그 메시지의 첨부 참조를 비웁니다. 변경 참조는 재생성 성공 시 답변과 함께 저장됩니다. 기존 경로 필드의 재생성은 현재 요청의 선택을 사용합니다. 일회성 복구는 실패 요청에 선택된 첨부를 유지하며 해당 사본이 삭제되면 복구 자료도 폐기합니다. 이미지·PDF 바이트와 추출 본문은 대화 JSON에 복제하지 않습니다.

답변 준비 시 대화 메모리 사용 범위를 정한 다음 이전에 업로드한 텍스트 첨부를 원래 사용자 입력에 복원할 수 있습니다. 요약된 메시지, 모델에 파일로 직접 전달하는 형식, 기존 Workspace 참조는 건너뜁니다. 현재 턴에서 직접 고른 업로드 ID가 우선이며, 이전 이력에서 반복되는 ID는 가장 최근에 유지된 메시지에 한 번만 들어갑니다. 스트림의 `history_attachments` 이벤트는 이전 사본의 포함(`included`), 한도 초과(`limited`), 사용 불가(`unavailable`) 개수를 반환합니다. 복원한 사본은 새 메시지의 저장 참조에 추가되지 않습니다.

`GET /api/conversations/{id}`는 해당 대화 기록의 업로드 ID를 키로 쓰는 `attachment_files`를 반환합니다. 각 항목은 `filename`, `size_bytes`, `available`을 포함합니다. 메타데이터를 읽을 수 없으면 파일명과 크기는 null일 수 있습니다. 가용 여부는 로컬 메타데이터를 기준으로 표시하며, 검사와 전송 시 사본 내용을 검증합니다.

새 `POST /api/chat` 요청에는 클라이언트가 발급한 UUID를 `client_message_id`로 보낼 수 있습니다. 스트림이 끊겼을 때 대화 상세에서 해당 ID로 저장된 사용자 메시지를 확인할 수 있습니다. 이 ID를 다시 보내도 중복 요청을 걸러내지는 않습니다.

### Office 첨부 추출

`POST /api/attachments/inspect`는 파일별 경고를 `files[].warnings`에 담아 반환합니다. 채팅에서는 새 Office 첨부와 대화 이력에서 복원한 사본에 같은 텍스트 추출 방식을 사용합니다.

DOCX 추출은 본문 순서, 제목 계층, 중첩 목록을 보존합니다. 목록 표시는 통일하며 Word에서 표시하는 번호와 다를 수 있습니다. 표의 셀은 `R2C3`처럼 행과 열로 표시합니다. 병합된 셀의 내용은 한 번만 포함합니다. 저장된 머리글과 바닥글에는 유형과 구역을 표시합니다.

XLSX 추출은 시트 이름과 셀 주소를 보존합니다. 수식 정보에는 확인할 수 있는 수식과 `saved_value` 또는 `saved_error`가 포함됩니다. 값이 없으면 `null`이며, 저장된 빈 문자열은 그대로 유지합니다. 배열 수식과 가상 분석 데이터 표 수식의 기준 셀에는 유형과 범위도 포함됩니다. 검사 응답은 누락된 값과 저장된 오류의 개수를 안내합니다.

PPTX 추출은 이미지 대체 텍스트, 차트 데이터, 발표자 노트를 슬라이드별로 표시합니다. 일반 차트에 저장된 계열과 0부터 시작하는 데이터 점의 인덱스를 읽습니다. X·Y 값과 버블 크기가 저장되어 있으면 각각 표시합니다. 누락된 점이 있어도 다른 점의 인덱스를 유지합니다. 저장된 차트 데이터가 없거나 지원하지 않는 형식이면 검사 응답에서 안내합니다.
