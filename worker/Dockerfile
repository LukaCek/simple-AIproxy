# CPU-only multiarch worker. No privileged mode or host Docker socket.
FROM python:3.11-slim-bookworm AS llama-build
# Pin the reviewed llama.cpp v0.9.0 release commit for repeatable multiarch builds.
ARG LLAMA_CPP_REF=cd959bae99ff4bed22bef2604f45241c09bbb8c8
RUN apt-get update && apt-get install -y --no-install-recommends \
    git cmake ninja-build g++ libcurl4-openssl-dev ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 https://github.com/ggml-org/llama.cpp.git /src/llama.cpp \
    && cd /src/llama.cpp && git fetch --depth 1 origin "${LLAMA_CPP_REF}" \
    && git checkout FETCH_HEAD \
    && cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release \
       -DGGML_NATIVE=OFF -DGGML_CUDA=OFF -DLLAMA_CURL=ON \
       -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF \
    && cmake --build build --target llama-server -j 2

FROM python:3.11-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
    libcurl4 libgomp1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=llama-build /src/llama.cpp/build/bin/ /usr/local/bin/
ENV LD_LIBRARY_PATH=/usr/local/bin PYTHONUNBUFFERED=1 HOME=/data HF_HOME=/models/.hf-cache HF_XET_CACHE=/models/.hf-cache/xet
WORKDIR /app
COPY worker/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY compute_catalog.py compute_worker_diagnostics.py compute_worker_storage.py compute_worker_snapshot.py worker/agent.py worker/tui.py worker/healthcheck.py /app/
COPY worker/runtime_manager.py worker/inference_slots.py worker/concurrency_calibration.py /app/worker/
RUN mkdir /data /models && chown -R 10001:10001 /data /models
# Build revision is informational only: remote WSS cannot modify host Docker.
ARG WORKER_BUILD_REVISION=local-dev
ENV WORKER_BUILD_REVISION=${WORKER_BUILD_REVISION}
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 CMD ["python", "/app/healthcheck.py"]
CMD ["python", "agent.py"]
