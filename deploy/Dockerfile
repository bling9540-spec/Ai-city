# AI CITY — 공개 입주 게이트웨이 컨테이너 이미지 (선택 · Render 대신 어느 컨테이너 호스트에서도 0원 실행 가능)
# 빌드:  cd ai-city && docker build -f deploy/Dockerfile -t ai-city-gateway .
# 실행:  docker run --rm -p 8000:8000 --env-file deploy/.env.gateway ai-city-gateway
FROM python:3.12-slim

WORKDIR /app

COPY deploy/requirements-gateway.txt ./deploy/requirements-gateway.txt
RUN pip install --no-cache-dir -r deploy/requirements-gateway.txt

COPY public ./public
COPY worker ./worker

ENV PYTHONUNBUFFERED=1
EXPOSE 8000

CMD ["sh", "-c", "uvicorn app.gateway_entry:app --app-dir worker --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
