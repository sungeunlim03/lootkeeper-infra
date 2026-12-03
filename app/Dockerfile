# LootKeeper 앱 이미지 (receiver · dispatcher · item-server · status-api 공용)
# 빌드 범위(context)는 app/ 폴더만. 저장소 루트의 secrets/·terraform/ 은 빌드에 들어갈 수 없다.
# 로컬 실패 테스트(T1~T7)를 돌린 Python 버전(3.13)과 맞춘다.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /srv

# 의존성 먼저 설치 (코드만 바뀌면 이 층은 다시 쓰인다)
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY lootkeeper/ ./lootkeeper/

# root가 아닌 사용자로 실행
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app
USER 10001

# 실행 명령은 K8s 매니페스트에서 구성 요소별로 지정한다. 기본값은 receiver.
EXPOSE 8080
CMD ["uvicorn", "lootkeeper.receiver:app", "--host", "0.0.0.0", "--port", "8080"]
