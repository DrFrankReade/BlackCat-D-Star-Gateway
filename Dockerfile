FROM debian:bookworm-slim AS codec
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates cmake gcc libc6-dev make curl && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN curl -fsSL --retry 3 https://github.com/arancormonk/mbelib-neo/releases/download/v2.6.15/mbelib-neo-2.6.15-source.tar.gz -o codec.tgz \
    && echo '49cb50ce9356d6e81be15c694b167c4db2570cd623faf0cd8a51f2d478a66da6  codec.tgz' | sha256sum -c - \
    && tar xzf codec.tgz --strip-components=1 \
    && cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DMBELIB_ENABLE_NATIVE=OFF -DMBELIB_BUILD_EXAMPLES=OFF -DMBELIB_BUILD_TESTS=OFF -DCMAKE_INSTALL_LIBDIR=lib \
    && cmake --build build --parallel 2 && cmake --install build --prefix /opt/codec

FROM codec AS voice
WORKDIR /opt/piper
RUN base=https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/amy/medium \
    && for file in en_US-amy-medium.onnx en_US-amy-medium.onnx.json MODEL_CARD; do \
         curl -fsSL --retry 3 "$base/$file" -o "$file" || exit 1; \
       done \
    && echo 'b3a6e47b57b8c7fbe6a0ce2518161a50f59a9cdd8a50835c02cb02bdd6206c18  en_US-amy-medium.onnx' | sha256sum -c -

FROM python:3.12-slim-bookworm
COPY --from=codec /opt/codec/lib/libmbe-neo.so.2.6.15 /usr/local/lib/
COPY --from=codec /opt/codec/share/doc/ /usr/local/share/doc/
RUN ldconfig
WORKDIR /app
RUN pip install --no-cache-dir 'aiohttp==3.14.5' 'psycopg[binary]==3.3.9' 'tomlkit==0.15.3' 'Pillow==13.0.0' 'PyJWT[crypto]==2.15.1' 'piper-tts==1.9.0' 'soxr==1.2.0'
COPY --from=voice /opt/piper/ /opt/piper/
COPY harness.py speech.py station.py gateway.toml test_*.py ./
COPY terminal/ terminal/
RUN mkdir -p /app/logs /state /run/radio-edge && chown 10001:10001 /app/logs /state /run/radio-edge && chmod 0700 /run/radio-edge
USER 10001:10001
ENV PYTHONDONTWRITEBYTECODE=1
RUN python -m unittest -v
ENTRYPOINT ["python", "-u", "harness.py"]
