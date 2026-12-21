# 크로스핏 뉴스레터 에이전트

취미 크로스피터를 위해 매일 아침 대회·훈련·연구 소식을 골라 요약·검수한 뒤 Discord로 보내는 LangGraph 에이전트입니다.

- 코드: [`newsletter.py`](newsletter.py)
- 보고서: **[REPORT.md](REPORT.md)** (분야와 독자, 소스 채택표, 선별 방법, 구조도, 실행 기록, 회고)
- 실행 기록: [`logs/`](logs)

```bash
pip install -r requirements.txt
cp .env.example .env   # OPENAI_API_KEY, DISCORD_WEBHOOK_URL 입력
python newsletter.py --dry-run
```
