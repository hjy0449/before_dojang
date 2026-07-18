# 도장 전에 🏠
> 전세 계약서 & 등기부등본 AI 위험 분석 서비스

전세 계약 전, 계약서와 등기부등본을 업로드하면 6가지 핵심 위험 항목을 자동으로 분석해드립니다.

---

## 주요 기능

- **6대 체크리스트 자동 분석**
  - ① 등기부등본 인적사항 일치 여부
  - ② 선순위 채권(융자) 위험
  - ③ 대항력 확보 날짜 싸움
  - ④ 수리비·관리비 책임 소재
  - ⑤ 등기부등본 발급일 확인
  - ⑥ 전세가율 (보증금/매매시세)

- **추가 문서 추천** — 분석 결과에 따라 확인이 필요한 문서를 자동 추천
- **AI 챗봇** — 리포트 결과에 대한 추가 질문 가능

---

## 기술 스택

| 구분 | 기술 |
|---|---|
| Frontend | HTML / CSS / JavaScript |
| Backend | Python / Flask |
| AI | Upstage Document Digitization API, Solar LLM (Chat Completions) |

---

## 시스템 구조

```
계약서/등기부등본 이미지
        ↓
OCR & Document Parse (Upstage Document Digitization API)
        ↓
Information Extract (Solar LLM)
        ↓
Solar LLM 1차 — 문서 이해 및 위험 요소 파악
        ↓
Python / Flask — 수치 계산 (전세가율, 채권합산, 날짜 디데이)
        ↓
Solar LLM 2차 — 최종 위험도 리포트 생성
        ↓
최종 위험도 리포트 + AI 챗봇
```

---

## 파일 구조

```
도장전에/
├── app.py          # Flask 백엔드
├── .env            # API 키 (git 제외)
├── .gitignore
├── requirements.txt
├── README.md
└── static/
    └── index.html  # 프론트엔드
```

---

## 설치 및 실행

### 1. 패키지 설치
```bash
pip install flask flask-cors requests python-dotenv
```

### 2. 환경변수 설정
`.env` 파일 생성 후 Upstage API 키 입력
```
UPSTAGE_API_KEY=your_api_key_here
```

### 3. 서버 실행
```bash
python app.py
```

### 4. 접속
브라우저에서 `http://localhost:5000` 접속

---

## 사용 방법

1. **계약서 사진** 업로드 (PDF 또는 이미지)
2. **등기부등본 사진** 업로드 (PDF 또는 이미지)
3. **전입신고 예정일** 입력
4. **매매시세** 입력 (선택)
5. **6가지 항목 검사하기** 버튼 클릭
6. 분석 결과 확인 후 챗봇으로 추가 질문

---

## API 연동

Upstage API 키 하나로 모든 기능을 사용할 수 있습니다.

- `POST /v1/document-digitization` — OCR 및 문서 파싱
- `POST /v1/chat/completions` — Solar LLM (정보 추출, 1차 분석, 2차 리포트, 챗봇)

---

## 주의사항

- 본 서비스는 **1차 점검용**이며 법률 자문을 대체하지 않습니다
- 업로드된 문서는 분석 후 즉시 삭제됩니다
- HUG 전세보증금 반환보증 가이드라인 기반으로 분석합니다

---

## 개발

세종대학교 인공지능데이터사이언스학과  
2026 Upstage 교내 공모전 캡스톤 프로젝트