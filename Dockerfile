FROM python:3.11-slim

RUN apt-get update && apt-get install -y \
    curl git wget ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 https://github.com/facefusion/facefusion /facefusion
RUN pip install -r /facefusion/requirements.txt || true
RUN pip install runpod

COPY rp_handler.py /rp_handler.py
ENTRYPOINT ["python", "-u", "/rp_handler.py"]
