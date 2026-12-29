FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY service service
COPY trial trial
RUN useradd --create-home keya && mkdir -p trial/calls && chown keya trial/calls
USER keya
EXPOSE 8091
CMD ["python", "-m", "service.main"]
