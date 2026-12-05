# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
WORKDIR /app
RUN --mount=type=secret,id=build_ca,target=/run/secrets/build_ca,mode=0444 \
    if [ -f /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi; \
     pip install --no-cache-dir 'fast-alpr==0.4.0' 'onnxruntime-openvino==1.24.1' 'aiohttp==3.13.3' 'psutil==7.2.1'
COPY engine.py vehicle.py /app/
RUN --mount=type=secret,id=build_ca,target=/run/secrets/build_ca,mode=0444 \
    if [ -f /run/secrets/build_ca ]; then export SSL_CERT_FILE=/run/secrets/build_ca REQUESTS_CA_BUNDLE=/run/secrets/build_ca; fi; \
    python -c "from urllib.request import urlretrieve; urlretrieve('https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_s.onnx', '/app/vehicle.onnx')" && \
    echo 'c5c2d13e59ae883e6af3b45daea64af4833a4951c92d116ec270d9ddbe998063  /app/vehicle.onnx' | sha256sum -c - && \
    python engine.py
RUN --mount=type=secret,id=build_ca,target=/run/secrets/build_ca,mode=0444 \
    sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources && \
    if [ -f /run/secrets/build_ca ]; then printf 'Acquire::https::CaInfo "/run/secrets/build_ca";\n' > /etc/apt/apt.conf.d/99build-ca; fi && \
    apt-get update && apt-get install -y --no-install-recommends ffmpeg && \
    rm -f /etc/apt/apt.conf.d/99build-ca && rm -rf /var/lib/apt/lists/*
COPY addon.py tracker.py /app/
CMD ["python", "addon.py"]
