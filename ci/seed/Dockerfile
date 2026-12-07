# Seed data for A2C, copied into the site-config job by an init container.
# Every pack in SEED_PACKS is baked into the image as /seed/<pack>. Which of them a deployment
# loads is chosen with siteConfig.seed.packs in the Helm values, not here.
FROM alpine:3.20 AS data
ARG OPENG2P_DATA_REPO=https://github.com/Centre-for-Open-Societal-Systems/openg2p-data.git
# A branch, tag or commit. Jenkins passes the commit develop points at, so the clone layer is rebuilt
# when the data changes and is reused from the cache only when it has not.
ARG OPENG2P_DATA_REF=develop
# Folder of the data repository that holds the seed packs.
ARG SEED_DATA_PATH=oan-seed
# Comma separated <pack>=<folder under SEED_DATA_PATH>, for example
# master=a2c-master,demo=a2c-demo,uganda=a2c-uganda
ARG SEED_PACKS=master=a2c-master
RUN apk add --no-cache git \
  && git init -q /openg2p-data \
  && git -C /openg2p-data fetch -q --depth 1 "${OPENG2P_DATA_REPO}" "${OPENG2P_DATA_REF}" \
  && git -C /openg2p-data checkout -q FETCH_HEAD \
  && mkdir -p /out \
  && for entry in $(echo "${SEED_PACKS}" | tr ',' ' '); do \
       pack="${entry%%=*}"; folder="${entry#*=}"; \
       case "${pack}" in ""|*[!a-z0-9_-]*) echo "Bad pack name '${pack}' in SEED_PACKS" >&2; exit 1;; esac; \
       test -d "/openg2p-data/${SEED_DATA_PATH}/${folder}" \
         || { echo "${SEED_DATA_PATH}/${folder} not found for pack '${pack}'" >&2; exit 1; }; \
       mkdir -p "/out/${pack}" && cp -a "/openg2p-data/${SEED_DATA_PATH}/${folder}/." "/out/${pack}/"; \
     done

FROM busybox:1.36
ARG OPENG2P_DATA_REF=develop
ARG SEED_PACKS=master=a2c-master
LABEL org.oan.openg2p-data-ref="${OPENG2P_DATA_REF}" \
      org.oan.seed-packs="${SEED_PACKS}"
COPY --from=data /out/ /seed/
COPY load.py /seed/load.py
RUN chmod -R a+rX /seed
