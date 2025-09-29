import json
import boto3
import urllib.parse
import urllib3
import time
import os
import base64
from datetime import datetime, timedelta, timezone

# --- Datadog API Client 라이브러리 임포트 ---
from datadog_api_client.v2 import ApiClient, ApiException, Configuration
from datadog_api_client.v2.api import logs_api
from datadog_api_client.v2.models import LogsListRequest, LogsQueryFilter, LogsSort, LogsListRequestPage

# --- ⚙️ 사용자 설정 영역 (환경 변수로 관리) ---
BEDROCK_MODEL_ID = os.environ.get('BEDROCK_MODEL_ID', 'anthropic.claude-3-haiku-20240307-v1:0')
BEDROCK_REGION = os.environ.get('BEDROCK_REGION', 'ap-northeast-2')
DATADOG_SECRET_ARN = os.environ.get('DATADOG_SECRET_ARN')
DATADOG_SITE = os.environ.get('DATADOG_SITE')
# --- ------------------------------------ ---

# AWS 클라이언트 초기화
secrets_manager = boto3.client('secretsmanager')
bedrock_runtime = boto3.client('bedrock-runtime', region_name=BEDROCK_REGION)
lambda_client = boto3.client('lambda')
http = urllib3.PoolManager()

# Datadog API 키를 Secrets Manager에서 가져오는 함수
def get_datadog_keys():
    response = secrets_manager.get_secret_value(SecretId=DATADOG_SECRET_ARN)
    secret = json.loads(response['SecretString'])
    return secret['api_key'], secret['app_key']

# --- ✨ Datetime 객체 JSON 변환기 ---
def json_datetime_serializer(obj):
    """datetime 객체를 ISO 8601 문자열로 변환하는 JSON 직렬화 함수"""
    if isinstance(obj, (datetime,)):
        return obj.isoformat()
    raise TypeError ("Type %s not serializable" % type(obj))
# --- --------------------------- ---

def lambda_handler(event, context):
    # Datadog 클라이언트 초기화는 비동기 워커로 이동
    if 'is_async_invocation' in event:
        return run_async_worker(event, context)

    try:
        raw_body = event['body']
        if event.get('isBase64Encoded', False):
            raw_body = base64.b64decode(raw_body).decode('utf-8')
            
        slack_payload = urllib.parse.parse_qs(raw_body)
        user_question = slack_payload.get('text', [''])[0]
        response_url = slack_payload.get('response_url', [''])[0]
        
        if not response_url:
            raise ValueError("Parsed response_url is empty.")

    except Exception as e:
        print(f"Error parsing Slack request: {e}")
        return {'statusCode': 400, 'body': json.dumps({'text': f'요청 파싱 오류: {e}'})}

    async_payload = {
        'is_async_invocation': True,
        'user_question': user_question,
        'response_url': response_url
    }
    lambda_client.invoke(
        FunctionName=context.function_name,
        InvocationType='Event',
        Payload=json.dumps(async_payload)
    )

    return {
        'statusCode': 200,
        'headers': {'Content-Type': 'application/json'},
        'body': json.dumps({'text': f"🤔 AI가 '**{user_question}**' 요청을 분석 중입니다... 잠시만 기다려주세요."})
    }

def run_async_worker(event, context):
    user_question = event['user_question']
    response_url = event['response_url']

    try:
        # Datadog API 클라이언트 설정 (비동기 워커 내부)
        DD_API_KEY, DD_APP_KEY = get_datadog_keys()
        configuration = Configuration()
        configuration.api_key['apiKeyAuth'] = DD_API_KEY
        configuration.api_key['appKeyAuth'] = DD_APP_KEY
        configuration.server_variables['site'] = DATADOG_SITE
        api_client = ApiClient(configuration)
        logs_client = logs_api.LogsApi(api_client)

        prompt_to_query = f"""
        Human: 당신은 Datadog 로그 검색 전문가입니다.
        사용자의 다음 질문을 Datadog 로그 탐색(Log Explorer)에서 사용할 수 있는 '검색어(search query)' 부분만으로 변환해주세요.
        ## 규칙:
        1. 시간 범위(@timestamp, from, to)나 결과 개수(limit)에 대한 내용은 절대 검색어에 포함하지 마세요.
        2. 모든 검색어에는 기본적으로 'service:skyline-app'이 포함되어야 합니다.
        3. 다른 설명 없이, 최종 검색어만 한 줄로 반환해주세요.
        ## 예시:
        - 사용자 질문: "최근 10분간 발생한 에러 로그 5개 보여줘"
        - Assistant: service:skyline-app status:error
        ## 사용자 질문:
        "{user_question}"
        Assistant:
        """
        datadog_query = ask_bedrock(prompt_to_query)
        print(f"Generated Datadog Query: {datadog_query}")
        
        update_slack(response_url, f"✅ 요청 접수\n🔄 Datadog에서 로그를 검색 중입니다...\n```\n{datadog_query}\n```")

        now = datetime.now(timezone.utc)
        query_filter = LogsQueryFilter(
            query=datadog_query,
            _from=(now - timedelta(days=1)).isoformat(),
            to=now.isoformat()
        )
        
        page_config = LogsListRequestPage(limit=20)
        body = LogsListRequest(filter=query_filter, sort=LogsSort.TIMESTAMP_DESCENDING, page=page_config)
        
        api_response = logs_client.list_logs(body=body)
        
        log_results = [log.attributes.to_dict() for log in api_response.data]

        update_slack(response_url, f"✅ 검색 완료\n🔄 AI가 분석 결과를 요약 중입니다...")
        
        # --- ✨ 수정된 부분: json.dumps에 default 옵션 추가 ---
        log_results_json = json.dumps(log_results, indent=2, ensure_ascii=False, default=json_datetime_serializer)

        prompt_to_answer = f"""
        Human: 당신은 EKS에서 실행되는 Spring Boot 애플리케이션의 로그 분석 전문가입니다.
        다음은 사용자의 질문과 그에 대한 Datadog 로그 검색 결과입니다.
        이 결과를 바탕으로 사용자의 원래 질문에 대해 한국어로 명확하고 친절하게 답변해주세요.
        결과를 단순히 나열하지 말고, 핵심적인 내용을 요약하고 개발자가 다음 행동을 취할 수 있는 인사이트를 제공해주세요.

        사용자 질문: "{user_question}"

        Datadog 로그 검색 결과 (JSON):
        {log_results_json}

        Assistant:
        """
        final_answer = ask_bedrock(prompt_to_answer)

        update_slack(response_url, f"✅ **'{user_question}'** 요청에 대한 분석 결과입니다:\n\n{final_answer}")

    except ApiException as e:
        error_message = f"Datadog API 오류가 발생했습니다: {e.body}"
        print(error_message)
        update_slack(response_url, error_message)
    except Exception as e:
        error_message = f"알 수 없는 오류가 발생했습니다: {e}"
        print(error_message)
        update_slack(response_url, error_message)

    return {'status': 'OK'}

def ask_bedrock(prompt):
    body = json.dumps({
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": 4096,
        "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}]
    })
    response = bedrock_runtime.invoke_model(body=body, modelId=BEDROCK_MODEL_ID)
    response_body = json.loads(response.get('body').read())
    return response_body['content'][0]['text']

def update_slack(url, text):
    response = http.request('POST', url,
                             headers={'Content-Type': 'application/json'},
                             body=json.dumps({'text': text}))
    return response.status