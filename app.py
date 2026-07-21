import os
import json
import re
from datetime import datetime
import requests
from flask import Flask, request, jsonify
from flask_cors import CORS
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
CORS(app)

UPSTAGE_API_KEY = os.environ.get("UPSTAGE_API_KEY")
BASE_URL = os.environ.get("BASE_URL", "https://api.upstage.ai/v1")
HEADERS = {"Authorization": f"Bearer {UPSTAGE_API_KEY}"}

# 에이전트 설정
CONTRACT_AGENT_ID = os.environ.get("CONTRACT_AGENT_ID")
CONTRACT_CONFIG_ID = os.environ.get("CONTRACT_CONFIG_ID", "1")
REGISTRY_AGENT_ID = os.environ.get("REGISTRY_AGENT_ID")
REGISTRY_CONFIG_ID = os.environ.get("REGISTRY_CONFIG_ID", "1")
AGENT_BASE_URL = "https://api.upstage.ai/v2/agents"

# ================================================================
# STEP 1 & 2: 에이전트 호출 (Parse + Extract 통합)
# ================================================================

def call_agent(agent_id, config_id, file_storage):
    """Upstage 에이전트 호출 - 업로드 → 실행 → 폴링"""
    
    # Step 1: 파일 업로드
    upload_res = requests.post(
        "https://api.upstage.ai/v2/files",
        headers=HEADERS,
        files={"file": (file_storage.filename, file_storage.stream, file_storage.mimetype)},
        data={"purpose": "user_data"}
    )
    upload_res.raise_for_status()
    file_id = upload_res.json()["id"]

    # Step 2: 에이전트 실행
    run_res = requests.post(
        "https://api.upstage.ai/v2/responses",
        headers={**HEADERS, "Content-Type": "application/json"},
        json={
            "model": agent_id,
            "config_id": config_id,
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_file", "file_id": file_id}]
                }
            ]
        }
    )
    run_res.raise_for_status()
    job_id = run_res.json()["id"]

    # Step 3: 폴링 (완료될 때까지 대기)
    import time
    for _ in range(30):  # 최대 30번 (약 60초)
        poll_res = requests.get(
            f"https://api.upstage.ai/v2/responses/{job_id}",
            headers=HEADERS
        )
        poll_res.raise_for_status()
        poll_data = poll_res.json()
        status = poll_data.get("status")

        if status == "completed":
            return poll_data
        elif status == "failed":
            raise Exception(f"에이전트 실행 실패: {poll_data}")
        
        time.sleep(2)  # 2초 대기 후 재시도

    raise Exception("에이전트 응답 시간 초과")


def _parse_agent_result(result):
    """에이전트 결과에서 JSON 추출"""
    try:
        output = result.get("output", [])
        for item in output:
            content = item.get("content", [])
            for c in content:
                if c.get("type") == "output_text":
                    raw = c.get("text", "")
                    raw = re.sub(r"^```json|```$", "", raw.strip(), flags=re.MULTILINE).strip()
                    return json.loads(raw)
    except (json.JSONDecodeError, TypeError, AttributeError):
        pass
    return {}


def extract_contract_fields(file_storage):
    """계약서 에이전트로 필드 추출"""
    result = call_agent(CONTRACT_AGENT_ID, CONTRACT_CONFIG_ID, file_storage)
    data = _parse_agent_result(result)

    return {
        "landlord_name": data.get("임대인성명"),
        "landlord_address": data.get("소재지"),
        "deposit": data.get("보증금"),
        "move_in_date": data.get("잔금일"),
        "contract_date": None,
        "repair_clause": None,
        "maintenance_fee_clause": None,
    }


def extract_registry_fields(file_storage):
    """등기부등본 에이전트로 필드 추출"""
    result = call_agent(REGISTRY_AGENT_ID, REGISTRY_CONFIG_ID, file_storage)
    data = _parse_agent_result(result)

    # 근저당 금액 파싱 (문자열 → 숫자)
    mortgage_str = data.get("근저당채권최고액", "") or ""
    mortgage_amount = 0
    numbers = re.findall(r'\d+', mortgage_str.replace(",", ""))
    if numbers:
        mortgage_amount = int(max(numbers, key=len))

    mortgages = [{"date": None, "max_claim_amount": mortgage_amount}] if mortgage_amount else []

    return {
        "owner_name": data.get("소유자성명"),
        "owner_address": data.get("소재지"),
        "mortgages": mortgages,
        "seizure": False,
        "issue_date": data.get("발급일자"),
        "building_type": None,
    }

# ================================================================
# STEP 3: Solar LLM 1차 — 문서 이해 및 위험 요소 파악
# ================================================================

def solar_first_pass(contract_fields, registry_fields):
    """
    Solar 1차: 추출된 필드만 보고 각 항목별 위험 요소를 파악.
    숫자 계산은 하지 않고, 정성적 판단만 담아.
    """
    system = (
        "너는 전세 계약서와 등기부등본을 분석하는 부동산 전문가야. "
        "아래 추출 데이터를 보고 6가지 항목에 대해 위험 요소를 파악해서 JSON으로만 반환해. "
        "숫자 계산(전세가율, 합산 등)은 하지 말고, 문서에서 읽은 값과 정성적 판단만 담아.\n\n"
        "출력 형식:\n"
        "{\n"
        '  "identity": {\n'
        '    "contract_landlord": "계약서 임대인 이름",\n'
        '    "registry_owner": "등기부 소유자 이름",\n'
        '    "address_match_note": "주소 일치 여부 설명"\n'
        '  },\n'
        '  "lien": {\n'
        '    "mortgage_list": [{"date": "YYYY-MM-DD", "amount": 채권최고액숫자}],\n'
        '    "total_max_claim": 합산채권최고액숫자,\n'
        '    "note": "위험 소견"\n'
        '  },\n'
        '  "date_priority": {\n'
        '    "mortgage_dates": ["근저당권 설정일 YYYY-MM-DD 목록"],\n'
        '    "note": "날짜 위험 소견"\n'
        '  },\n'
        '  "repair": {\n'
        '    "repair_clause_found": true/false,\n'
        '    "maintenance_clause_found": true/false,\n'
        '    "note": "수리비·관리비 위험 소견"\n'
        '  },\n'
        '  "freshness": {\n'
        '    "issue_date": "등기부 발급일 YYYY-MM-DD",\n'
        '    "contract_date": "계약일 YYYY-MM-DD",\n'
        '    "note": "발급일 위험 소견"\n'
        '  },\n'
        '  "building_type": "건물 용도"\n'
        "}"
    )
    user_content = (
        f"[계약서 추출 데이터]\n{json.dumps(contract_fields, ensure_ascii=False)}\n\n"
        f"[등기부등본 추출 데이터]\n{json.dumps(registry_fields, ensure_ascii=False)}"
    )
    payload = {
        "model": "solar-pro2",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ],
    }
    res = requests.post(f"{BASE_URL}/chat/completions", headers=HEADERS, json=payload)
    res.raise_for_status()
    raw = res.json()["choices"][0]["message"]["content"]
    raw = re.sub(r"^```json|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}
    
    
def _parse_amount(value):
    """문자열에서 숫자만 추출 (예: '금 사억 원정 (₩ 400,000,000)' → 400000000)"""
    if not value:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    numbers = re.findall(r'\d+', str(value).replace(",", ""))
    if numbers:
        return int(max(numbers, key=len))
    return 0

def _parse_date(value):
    """문자열 날짜를 YYYY-MM-DD로 변환 (예: '2026년 08월 10일' → '2026-08-10')"""
    if not value:
        return None
    # 이미 YYYY-MM-DD 형식이면 그대로
    if re.match(r'\d{4}-\d{2}-\d{2}', str(value)):
        return str(value)[:10]
    # '2026년 08월 10일' 형식 변환
    m = re.search(r'(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일', str(value))
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return None

# ================================================================
# STEP 4: Flask 수치 계산 (Python 정확도 보장)
# ================================================================

def calculate_metrics(contract_fields, registry_fields, solar1, move_in_date, market_price):
    metrics = {}

    # ① 인적사항 일치 (그대로)
    c_name = (solar1.get("identity", {}).get("contract_landlord") or
              contract_fields.get("landlord_name") or "")
    r_name = (solar1.get("identity", {}).get("registry_owner") or
              registry_fields.get("owner_name") or "")
    name_match = (c_name.replace(" ", "") == r_name.replace(" ", "")) if (c_name and r_name) else None
    metrics["identity"] = {
        "landlord_name": c_name,
        "owner_name": r_name,
        "name_match": name_match,
        "address_note": solar1.get("identity", {}).get("address_match_note", ""),
    }

    # ② 선순위 채권 계산 → deposit 파싱 추가
    deposit = _parse_amount(contract_fields.get("deposit"))
    total_max_claim = solar1.get("lien", {}).get("total_max_claim") or sum(
        (m.get("max_claim_amount") or 0)
        for m in (registry_fields.get("mortgages") or [])
    )
    estimated_loan = int(total_max_claim * 0.85)
    risk_amount = estimated_loan + deposit
    metrics["lien"] = {
        "deposit": deposit,
        "total_max_claim": total_max_claim,
        "estimated_loan": estimated_loan,
        "risk_amount": risk_amount,
    }

    # ③ 날짜 싸움 (그대로)
    mortgage_dates = solar1.get("date_priority", {}).get("mortgage_dates") or []
    later_mortgages = []
    if move_in_date and mortgage_dates:
        try:
            move_in = datetime.strptime(move_in_date, "%Y-%m-%d").date()
            for d in mortgage_dates:
                if d:
                    try:
                        if datetime.strptime(d, "%Y-%m-%d").date() >= move_in:
                            later_mortgages.append(d)
                    except ValueError:
                        pass
        except ValueError:
            pass
    metrics["date_priority"] = {
        "move_in_planned_date": move_in_date,
        "mortgage_dates": mortgage_dates,
        "later_mortgages": later_mortgages,
    }

    # ④ 수리비·관리비 (그대로)
    metrics["repair"] = {
        "has_repair_clause": bool(contract_fields.get("repair_clause")),
        "has_maintenance_clause": bool(contract_fields.get("maintenance_fee_clause")),
        "repair_clause": contract_fields.get("repair_clause"),
        "maintenance_clause": contract_fields.get("maintenance_fee_clause"),
    }

    # ⑤ 발급일 → 날짜 파싱 추가
    issue_date_str = _parse_date(
        solar1.get("freshness", {}).get("issue_date") or registry_fields.get("issue_date")
    )
    contract_date_str = _parse_date(
        solar1.get("freshness", {}).get("contract_date") or contract_fields.get("contract_date")
    )
    gap_days = None
    if issue_date_str and contract_date_str:
        try:
            gap_days = (
                datetime.strptime(contract_date_str, "%Y-%m-%d").date() -
                datetime.strptime(issue_date_str, "%Y-%m-%d").date()
            ).days
        except ValueError:
            pass
    metrics["freshness"] = {
        "issue_date": issue_date_str,
        "contract_date": contract_date_str,
        "gap_days": gap_days,
    }

    # ⑥ 전세가율 → deposit 이미 숫자라 그대로
    ratio = round((deposit / market_price) * 100, 1) if (market_price and deposit) else None
    metrics["jeonse_ratio"] = {
        "deposit": deposit,
        "market_price": market_price,
        "ratio": ratio,
    }

    metrics["building_type"] = solar1.get("building_type", "")

    return metrics

# ================================================================
# STEP 5: Solar LLM 2차 — 최종 리포트 생성 (수정본)
# ================================================================

def solar_second_pass(metrics, solar1, move_in_date, market_price):
    """
    Solar 2차: Flask 수치 계산 결과 + Solar 1차 분석을 받아
    프론트엔드 renderReport()와 바로 호환되는 JSON 리포트를 생성.
    """
    system = (
        "너는 전세사기 예방 서비스의 최종 분석 엔진이야. "
        "아래에 Python Flask가 계산한 정확한 수치들과, Solar 1차 분석 결과가 주어져. "
        "이를 바탕으로 최종 위험도 리포트를 아래 JSON 형식으로만 출력해. 다른 설명이나 마크다운 태그 외의 말은 절대 쓰지 마.\n\n"
        "판정 기준: danger = 즉시 확인/계약 재검토 필요, warn = 주의 및 추가 확인 필요, safe = 이상 없음\n"
        "score: danger 항목당 30점, warn 항목당 12점 합산 (최대 100점)\n"
        "explanation 작성 규칙: 근거 없는 확률(%)이나 통계 수치는 절대 쓰지 마. "
        "수치는 Flask 계산 결과(전세가율, 채권액, 날짜 일수)만 사용해.\n\n"
        "출력 JSON 형식:\n"
        "{\n"
        '  "score": 숫자,\n'
        '  "score_level": "danger" | "warn" | "safe",\n'
        '  "checks": [\n'
        '    {"id": "identity", "title": "등기부등본 인적사항 일치", "level": "...", "explanation": "쉬운 말로 2~3문장, 수치 포함"},\n'
        '    {"id": "lien", "title": "선순위 채권(융자) 위험", "level": "...", "explanation": "추정 실채권, 보증금+채권 합산액 수치 포함"},\n'
        '    {"id": "date_priority", "title": "대항력 확보 날짜 싸움", "level": "...", "explanation": "..."},\n'
        '    {"id": "repair", "title": "수리비·관리비 책임 소재", "level": "...", "explanation": "..."},\n'
        '    {"id": "freshness", "title": "등기부등본 발급일 확인", "level": "...", "explanation": "발급일 간격(일수) 포함"},\n'
        '    {"id": "jeonse_ratio", "title": "전세가율 (보증금/매매시세)", "level": "...", "explanation": "전세가율 % 수치 포함, 매매시세 미입력 시 언급"}\n'
        '  ],\n'
        '  "recommendations": [\n'
        '    {"title": "추가 확인 문서명", "reason": "왜 필요한지 1~2문장"}\n'
        '  ]\n'
        "}"
    )
    user_content = (
        f"[Flask 수치 계산 결과]\n{json.dumps(metrics, ensure_ascii=False)}\n\n"
        f"[Solar 1차 문서 분석 결과]\n{json.dumps(solar1, ensure_ascii=False)}\n\n"
        f"[사용자 추가 입력]\n전입신고 예정일: {move_in_date or '미입력'}, "
        f"매매시세: {f'{market_price:,}원' if market_price else '미입력'}"
    )
    payload = {
        "model": "solar-pro2",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user_content},
        ],
    }

    try:
        res = requests.post(f"{BASE_URL}/chat/completions", headers=HEADERS, json=payload)
        res.raise_for_status()
        raw = res.json()["choices"][0]["message"]["content"]

        # 마크다운 태그 제거 및 정규식 기반 JSON 오브젝트 파싱 (가장 시작되는 { 부터 끝나는 } 까지 extraction)
        raw_clean = re.sub(r"^```json|```$", "", raw.strip(), flags=re.MULTILINE).strip()
        json_match = re.search(r'\{.*\}', raw_clean, re.DOTALL)
        
        if json_match:
            return json.loads(json_match.group(0))
        return json.loads(raw_clean)

    except Exception as e:
        print(f"[Solar 2차 파싱 에러]: {e}")
        # 예외 발생 시 프론트엔드가 튕기지 않도록 기본 Fallback 구조 전달
        return {
            "score": 0,
            "score_level": "warn",
            "checks": [],
            "recommendations": [
                {"title": "리포트 생성 실패", "reason": "AI 응답 파싱 중 오류가 발생했습니다. 잠시 후 다시 시도해주세요."}
            ]
        }