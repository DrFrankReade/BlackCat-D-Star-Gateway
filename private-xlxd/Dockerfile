FROM debian:bookworm-slim AS build
ARG XLXD_COMMIT=087b42fc0336ca414f5b5a73c431d8401618c69d
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git g++ make
WORKDIR /src
RUN git init && git fetch --depth=1 https://github.com/LX3JL/xlxd.git "$XLXD_COMMIT" && git checkout --detach FETCH_HEAD && test "$(git rev-parse HEAD)" = "$XLXD_COMMIT"
# Keep the upstream DExtra, DPlus and DCS handlers (first three slots).
RUN cd src && sed -i '/create and initialize XLX - interlink/,/m_Protocols\[11\]->Init();/d' cprotocols.cpp \
    && sed -i -E '/^#define (RUN_AS_DAEMON|JSON_MONITOR)$/d; s/^(#define NB_OF_PROTOCOLS +)12/\13/; s/^(#define NB_OF_MODULES +)26/\11/; s/^(#define [A-Z]+_USE_RLX_SERVER +)1/\10/' main.h \
    && make -j4

FROM debian:bookworm-slim
WORKDIR /xlxd
COPY --from=build /src/src/xlxd /usr/local/bin/xlxd
COPY --from=build /src/license.txt /xlxd/license.txt
COPY xlxd.ini .
RUN touch xlxd.interlink xlxd.whitelist xlxd.blacklist xlxd.terminal dmrid.dat ysfnode.dat nxdn.csv
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/xlxd","/xlxd/xlxd.ini"]
