# Seed data for A2C, copied into the site-config job by an init container.
# Master data lives in openg2p-data under oan-seed/a2c-master; demo data lives under oan-seed/a2c-demo.
FROM alpine:3.20 AS data
ARG OPENG2P_DATA_REPO=https://github.com/Centre-for-Open-Societal-Systems/openg2p-data.git
# A branch, tag or commit. Jenkins passes the commit develop points at, so the clone layer is rebuilt
# when the data changes and is reused from the cache only when it has not.
ARG OPENG2P_DATA_REF=develop
ARG MASTER_SERVICE=a2c-master
ARG DEMO_SERVICE=a2c-demo
ARG INCLUDE_DEMO=false
RUN apk add --no-cache git \
  && git init -q /openg2p-data \
  && git -C /openg2p-data fetch -q --depth 1 "${OPENG2P_DATA_REPO}" "${OPENG2P_DATA_REF}" \
  && git -C /openg2p-data checkout -q FETCH_HEAD \
  && mkdir -p /out/master \
  && cp -a "/openg2p-data/oan-seed/${MASTER_SERVICE}/." /out/master/ \
  && if [ "${INCLUDE_DEMO}" = "true" ]; then \
       mkdir -p /out/demo && cp -a "/openg2p-data/oan-seed/${DEMO_SERVICE}/." /out/demo/; \
     fi

FROM busybox:1.36
ARG OPENG2P_DATA_REF=develop
ARG INCLUDE_DEMO=false
LABEL org.oan.openg2p-data-ref="${OPENG2P_DATA_REF}" \
      org.oan.seed-include-demo="${INCLUDE_DEMO}"
COPY --from=data /out/ /seed/
COPY load.py /seed/load.py
RUN chmod -R a+rX /seed
