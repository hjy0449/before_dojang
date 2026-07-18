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

# ================================================================
# STEP 1: OCR & Document Parse
# ================================================================

def parse_document(file_storage):
    """Upstage Document Digitization API로 이미지/PDF를 텍스트로 변환"""
    files = {"document": (file_storage.filename, file_storage.stream, file_storage.mimetype)}
    data = {"model": "document-parse", "output_formats": '["markdown"]', "ocr": "force"}
    res = requests.post(f"{BASE_URL}/document-digitization", headers=HEADERS, files=files, data=data)
    res.raise_for_status()
    body = res.json()
    return body.get("content", {}).get("markdown", "") or body.get("text", "")


# ================================================================
# STEP 2: Information Extract
# ================================================================

def _extract_json(markdown_text, schema_desc, example_keys):
    """Solar에 JSON 스키마를 강제해서 필드를 추출하는 공통 함수"""
    system = (
        "너는 한국 부동산 문서에서 정보를 추출하는 도구야. "
        "반드시 JSON 객체만 출력하고 다른 설명은 절대 쓰지 마. "
        f"추출할 필드: {schema_desc}. 값을 찾을 수 없으면 null로 채워."
    )
    payload = {
        "model": "solar-pro2",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": markdown_text[:6000]},
        ],
    }
    res = requests.post(f"{BASE_URL}/chat/completions", headers=HEADERS, json=payload)
    res.raise_for_status()
    raw = res.json()["choices"][0]["message"]["content"]
    raw = re.sub(r"^```json|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {k: None for k in example_keys}


def extract_contract_fields(markdown_text):
    """계약서에서 핵심 필드 추출"""
    schema = (
        "landlord_name(임대인 성명), landlord_address(임대인 주소), "
        "deposit(보증금, 숫자만 원 단위), move_in_date(입주일/잔금일, YYYY-MM-DD), "
        "contract_date(계약 체결일, YYYY-MM-DD), "
        "repair_clause(수리비/하자보수 책임 특약 원문, 없으면 null), "
        "maintenance_fee_clause(관리비 부담 특약 원문, 없으면 null)"
    )
    keys = ["landlord_name", "landlord_address", "deposit", "move_in_date",
            "contract_date", "repair_clause", "maintenance_fee_clause"]
    return _extract_json(markdown_text, schema, keys)


def extract_registry_fields(markdown_text):
    """등기부등본에서 핵심 필드 추출"""
    schema = (
        "owner_name(소유자 성명), owner_address(소유자 주소), "
        "mortgages(근저당권 목록, 배열, 각 항목은 {date: YYYY-MM-DD, max_claim_amount: 채권최고액 숫자}), "
        "seizure(압류/가압류 여부, true/false), "
        "issue_date(등기부등본 발급일 또는 열람일, YYYY-MM-DD), "
        "building_type(건물 용도/구조, 예: 다가구주택/단독주택/오피스텔/아파트)"
    )
    keys = ["owner_name", "owner_address", "mortgages", "seizure", "issue_date", "building_type"]
    return _extract_json(markdown_text, schema, keys)


# ================================================================
# STEP 3: Solar LLM 1차 — 문서 이해 및 위험 요소 파악
# ================================================================

def solar_first_pass(contract_fields, registry_fields, contract_text, registry_text):
    """
    Solar 1차: 추출된 필드 + 원문을 보고 각 항목별 위험 요소를 파악.
    숫자 계산은 하지 않고, '무엇이 위험해 보이는지'를 구조화해서 반환.
    """
    system = (
        "너는 전세 계약서와 등기부등본을 분석하는 부동산 전문가야. "
        "아래 추출 데이터와 원문을 보고 6가지 항목에 대해 위험 요소를 파악해서 JSON으로만 반환해. "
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
        f"[등기부등본 추출 데이터]\n{json.dumps(registry_fields, ensure_ascii=False)}\n\n"
        f"[계약서 원문 일부]\n{contract_text[:2500]}\n\n"
        f"[등기부등본 원문 일부]\n{registry_text[:2500]}"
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


# ================================================================
# STEP 4: Flask 수치 계산 (Python 정확도 보장)
# ================================================================

def calculate_metrics(contract_fields, registry_fields, solar1, move_in_date, market_price):
    """
    Flask에서 수치 계산만 담당.
    Solar 1차 결과 + 추출 필드를 조합해서 정확한 숫자를 계산.
    """
    metrics = {}

    # ① 인적사항 일치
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

    # ② 선순위 채권 계산
    deposit = contract_fields.get("deposit") or 0
    total_max_claim = solar1.get("lien", {}).get("total_max_claim") or sum(
        (m.get("max_claim_amount") or 0)
        for m in (registry_fields.get("mortgages") or [])
    )
    estimated_loan = int(total_max_claim * 0.85)  # 채권최고액의 85% = 추정 실채권
    risk_amount = estimated_loan + deposit
    metrics["lien"] = {
        "deposit": deposit,
        "total_max_claim": total_max_claim,
        "estimated_loan": estimated_loan,
        "risk_amount": risk_amount,
    }

    # ③ 날짜 싸움 계산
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

    # ④ 수리비·관리비
    metrics["repair"] = {
        "has_repair_clause": bool(contract_fields.get("repair_clause")),
        "has_maintenance_clause": bool(contract_fields.get("maintenance_fee_clause")),
        "repair_clause": contract_fields.get("repair_clause"),
        "maintenance_clause": contract_fields.get("maintenance_fee_clause"),
    }

    # ⑤ 등기부등본 발급일 확인
    issue_date_str = (solar1.get("freshness", {}).get("issue_date") or
                      registry_fields.get("issue_date"))
    contract_date_str = (solar1.get("freshness", {}).get("contract_date") or
                         contract_fields.get("contract_date"))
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

    # ⑥ 전세가율 계산
    ratio = round((deposit / market_price) * 100, 1) if (market_price and deposit) else None
    metrics["jeonse_ratio"] = {
        "deposit": deposit,
        "market_price": market_price,
        "ratio": ratio,
    }

    metrics["building_type"] = solar1.get("building_type", "")

    return metrics


# ================================================================
# STEP 5: Solar LLM 2차 — 최종 리포트 생성
# ================================================================

def solar_second_pass(metrics, solar1, move_in_date, market_price):
    """
    Solar 2차: Flask 수치 계산 결과 + Solar 1차 분석을 받아
    프론트엔드 renderReport()와 바로 호환되는 JSON 리포트를 생성.
    """
    system = (
        "너는 전세사기 예방 서비스의 최종 분석 엔진이야. "
        "아래에 Python Flask가 계산한 정확한 수치들과, Solar 1차 분석 결과가 주어져. "
        "이를 바탕으로 최종 위험도 리포트를 아래 JSON 형식으로만 출력해. 다른 설명은 절대 쓰지 마.\n\n"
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
    res = requests.post(f"{BASE_URL}/chat/completions", headers=HEADERS, json=payload)
    res.raise_for_status()
    raw = res.json()["choices"][0]["message"]["content"]
    raw = re.sub(r"^```json|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {"score": 0, "score_level": "warn", "checks": [], "recommendations": []}


# ================================================================
# API 라우트
# ================================================================

@app.route("/api/analyze", methods=["POST"])
def analyze():
    if "contract" not in request.files or "registry" not in request.files:
        return jsonify({"error": "contract(계약서)와 registry(등기부등본) 파일이 모두 필요합니다."}), 400

    move_in_date = request.form.get("move_in_date")
    market_price_raw = request.form.get("market_price")
    market_price = int(market_price_raw) if market_price_raw and market_price_raw.isdigit() else None

    # STEP 1: OCR & Document Parse
    contract_text = parse_document(request.files["contract"])
    registry_text = parse_document(request.files["registry"])

    # STEP 2: Information Extract
    contract_fields = extract_contract_fields(contract_text)
    registry_fields = extract_registry_fields(registry_text)

    # STEP 3: Solar LLM 1차 — 문서 이해
    solar1 = solar_first_pass(contract_fields, registry_fields, contract_text, registry_text)

    # STEP 4: Flask 수치 계산
    metrics = calculate_metrics(contract_fields, registry_fields, solar1, move_in_date, market_price)

    # STEP 5: Solar LLM 2차 — 최종 리포트 생성
    report = solar_second_pass(metrics, solar1, move_in_date, market_price)

    # 챗봇용 원문 데이터 추가
    report["contract_text"] = contract_text
    report["registry_text"] = registry_text
    report["contract_fields"] = contract_fields
    report["registry_fields"] = registry_fields
    report["metrics"] = metrics

    return jsonify(report)


@app.route("/api/chat", methods=["POST"])
def chat():
    """리포트 결과 기반 자유 질의응답 챗봇"""
    data = request.get_json(force=True) or {}
    question = (data.get("question") or "").strip()
    context = data.get("context") or {}
    history = data.get("history") or []

    if not question:
        return jsonify({"error": "question이 필요합니다."}), 400

    system = (
        "너는 방금 전세 계약서와 등기부등본을 분석해준 조력자야. "
        "아래는 그 분석 결과야. 이걸 근거로 사용자 질문에 쉬운 말로 2~4문장으로 답해. "
        "분석 결과에 없는 사실은 추측하지 말고 '문서로는 확인이 안 된다'고 솔직히 말해. "
        "법률 자문이 아니라 1차 점검 도움임을 과하지 않게 인지시켜.\n\n"
        f"분석 결과: {json.dumps(context, ensure_ascii=False)[:5000]}"
    )
    messages = [{"role": "system", "content": system}]
    for h in history[-10:]:
        messages.append({"role": "assistant" if h.get("role") == "assistant" else "user",
                         "content": h.get("content", "")})
    messages.append({"role": "user", "content": question})

    payload = {"model": "solar-pro2", "messages": messages}
    res = requests.post(f"{BASE_URL}/chat/completions", headers=HEADERS, json=payload)
    res.raise_for_status()
    answer = res.json()["choices"][0]["message"]["content"]

    return jsonify({"answer": answer})

@app.route("/")
def index():
    return app.send_static_file("index.html")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)