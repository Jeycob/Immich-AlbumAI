FROM pytorch/pytorch:2.11.0-cuda12.8-cudnn9-runtime

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/cache/huggingface \
    TORCH_HOME=/cache/torch \
    PATH=/opt/venv/bin:$PATH

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN apt-get update && \
    apt-get install -y --no-install-recommends python3-venv && \
    rm -rf /var/lib/apt/lists/*
RUN /usr/bin/python3 -m venv --system-site-packages /opt/venv && \
    python -m pip install --upgrade pip && \
    python -m pip install -r /app/requirements.txt
RUN python -m pip uninstall -y opencv-python && \
    python -m pip install --no-deps --force-reinstall opencv-python-headless==5.0.0.93

COPY curate.py /app/curate.py

ENTRYPOINT ["python", "/app/curate.py"]
