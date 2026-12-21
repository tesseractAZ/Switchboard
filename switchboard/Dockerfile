# --------------------------------------------------------------------------- #
# Base image — written HERE and nowhere else.
#
# Until v0.100.6 it lived in build.yaml, and this file declared a bare
# `ARG BUILD_FROM` for the Supervisor to fill in. On the 2026-09-14 update to
# v0.100.6 the Supervisor logged "uses build.yaml which is deprecated. Move build
# parameters into the Dockerfile directly." Since Supervisor 2026.04.0
# (home-assistant/supervisor#6694) BUILD_FROM is passed ONLY while a build.yaml
# exists, so the release that drops that compatibility path would have blanked
# both FROM lines and failed every on-device update. The running container
# survives a failed build, so the symptom would have been an update that never
# lands.
#
# Deliberately NOT named BUILD_FROM. A Supervisor older than 2026.04.0 ALWAYS
# passes --build-arg BUILD_FROM, and with no build.yaml it falls back to
# ghcr.io/home-assistant/{arch}-base:latest, which would silently override a
# default of that name with an unpinned, different Alpine. Nothing passes
# SWITCHBOARD_BASE_IMAGE, not the Supervisor and not CI or the release workflow,
# so this line is what builds everywhere.
#
# base:3.21 is a multi-platform manifest; BuildKit takes the child matching the
# --platform the Supervisor passes. Its amd64 and arm64 children are the same
# digests as the amd64-base:3.21 / aarch64-base:3.21 images build.yaml named
# (checked 2026-09-14), so the move changes where the base is written, not what
# is built. Keep it pinned: the package notes below are Alpine 3.21's.
# tests/test_build_config.py pins all of this.
# --------------------------------------------------------------------------- #
ARG SWITCHBOARD_BASE_IMAGE=ghcr.io/home-assistant/base:3.21

# --------------------------------------------------------------------------- #
# Stage 1 — build whisper.cpp (offline speech-to-text for the voice operator).
# Vosk ships only glibc (manylinux) wheels and no Alpine apk, so it can't run on
# musl; whisper.cpp is plain C++/CMake and builds cleanly against musl. This
# builder stage compiles a static whisper-cli and fetches the model; the
# multi-stage COPY keeps the toolchain + sources out of the shipped image.
# --------------------------------------------------------------------------- #
FROM ${SWITCHBOARD_BASE_IMAGE} AS whisper-builder
ARG WHISPER_REF=v1.7.4
ARG WHISPER_MODEL=base.en
RUN apk add --no-cache build-base cmake git wget
RUN git clone --depth 1 --branch "${WHISPER_REF}" \
        https://github.com/ggerganov/whisper.cpp /src \
    && cmake -S /src -B /src/build \
        -DCMAKE_BUILD_TYPE=Release \
        -DBUILD_SHARED_LIBS=OFF \
        -DGGML_OPENMP=OFF \
        -DWHISPER_BUILD_TESTS=OFF \
        -DWHISPER_BUILD_EXAMPLES=ON \
    && cmake --build /src/build -j"$(nproc)" --target whisper-cli whisper-server \
    && install -D /src/build/bin/whisper-cli   /out/usr/bin/whisper-cli \
    && install -D /src/build/bin/whisper-server /out/usr/bin/whisper-server \
    && mkdir -p /out/usr/share/whisper \
    && wget -qO /out/usr/share/whisper/model.bin \
        "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-${WHISPER_MODEL}.bin"

# --------------------------------------------------------------------------- #
# Stage 2 — the add-on image.
# Asterisk 20 (PJSIP ships inside the main `asterisk` package on Alpine; chan_sip
# is dead). asterisk-sample-config supplies the stock config set Asterisk needs
# to boot; the legacy stacks those samples would enable (IAX2/UNISTIM/DUNDi/
# AEL/Lua) are noloaded by the generated modules.conf. libstdc++ is the only
# extra runtime dep whisper-cli needs (built static, OpenMP off).
#
# py3-asyncssh is the SSH server in front of the operator console
# (console-ssh/server.py). It comes from apk, not pip, so its compiled
# dependency (py3-cryptography) is Alpine's musl build. The import check runs in
# the same layer as the install: without the package the SSH service would exit
# at start and s6 would restart it for ever, leaving the console unreachable.
# --------------------------------------------------------------------------- #
FROM ${SWITCHBOARD_BASE_IMAGE}

RUN apk add --no-cache \
        asterisk \
        asterisk-sample-config \
        python3 \
        py3-pip \
        py3-asyncssh \
        libstdc++ \
        tzdata \
    && python3 -c "import asyncssh" \
    && pip install --no-cache-dir --break-system-packages \
        "fastapi==0.115.*" \
        "uvicorn==0.32.*" \
        "jinja2==3.1.*" \
    && rm -rf /var/cache/apk/*

# Optional extra, best-effort: music-on-hold sounds. (No Opus/HD codec package —
# Switchboard is G.711 µ-law only, so there is nothing to negotiate up to.)
RUN apk add --no-cache asterisk-sounds-moh 2>/dev/null || true

# espeak-ng: tiny offline text-to-speech, used by the home-automation voice
# operator to SPEAK dynamic strings (light names, on/off state, the room/light
# lists) that have no canned prompt and that Asterisk's SayUnixTime/SayNumber
# can't produce. Best-effort — if it's unavailable the automation flow degrades
# to canned prompts only (see switchboard-tts, which no-ops gracefully).
RUN apk add --no-cache espeak-ng 2>/dev/null \
      || echo "NOTE: espeak-ng unavailable; home-automation voice readback limited to canned prompts"

# ffmpeg: transcode a fetched TTS clip to the 8 kHz mono WAV Asterisk Playback needs,
# and shape the speech of every handset announcement (v0.121.0) and every spoken
# reply on a call (switchboard-tts, v0.122.0) for the phone band.
# Home Assistant's tts_proxy serves MP3 by default (even for Piper), which the pure-
# Python WAV reader can't decode — ffmpeg handles MP3/OGG/etc. Best-effort: without it
# the announce {url} branch is limited to WAV input (the {text} branch still works),
# and handset announcements and spoken replies play unmastered.
RUN apk add --no-cache ffmpeg 2>/dev/null \
      || echo "NOTE: ffmpeg unavailable; announce url-branch limited to WAV input, handset announcements and spoken replies unmastered"

# Asterisk modules for the operator page-all intercom (ConfBridge / Page) and
# message-waiting stutter tone (res_mwi_external). PJSIP, app_confbridge,
# app_page and res_mwi_external all ship inside the main `asterisk` package on
# Alpine 3.21; these explicit best-effort pulls are belt-and-suspenders for any
# release that splits them out, and never fail the build.
RUN for p in asterisk-page asterisk-confbridge asterisk-mwi-external; do \
        apk add --no-cache "$p" 2>/dev/null || true; \
    done; true

# Asterisk core English sound files (digits + time words) — needed by
# SayUnixTime / SayNumber for the talking clock and wake-up calls. µ-law matches
# the analog FXS path. Best-effort: a download hiccup must not fail the whole
# image (the clock just stays silent until the files are present).
ARG CORE_SOUNDS=asterisk-core-sounds-en-ulaw-current.tar.gz
RUN mkdir -p /var/lib/asterisk/sounds/en \
    && ( wget -qO /tmp/cs.tgz "https://downloads.asterisk.org/pub/telephony/sounds/${CORE_SOUNDS}" \
         && tar -xzf /tmp/cs.tgz -C /var/lib/asterisk/sounds/en \
         && rm -f /tmp/cs.tgz \
         && echo "core sounds installed ($(ls /var/lib/asterisk/sounds/en/digits | wc -l) digit files)" ) \
       || echo "NOTE: core sound download failed; time speech unavailable until added"

# whisper-cli + the recognition model, from the builder stage.
COPY --from=whisper-builder /out/ /

# Add-on rootfs: s6 service definitions, the config generator, the web UI, and
# the voice-operator scripts + prompt audio.
# WebSocket support for uvicorn, used ONLY by the Ingress operator console
# (/console/ws). Its own late layer, immediately before `COPY rootfs /`: folding
# it into the pip RUN above would invalidate the apk install, the sounds
# download and the whisper build stage on every future dependency touch.
#
# `websockets`, not `wsproto`: uvicorn's wsproto backend silently ignores
# --ws-max-size (and the ping/keepalive knobs), so the 64 KiB inbound cap the
# console has always enforced would become advisory. Pinned exactly, because
# uvicorn 0.32 drives the LEGACY websockets API, which upstream has announced
# for removal.
#
# The import assert runs in the SAME layer as the install so it can never be
# served from a cache whose parent changed. It is load-bearing: `--ws websockets`
# with the package missing makes uvicorn exit BEFORE binding, and s6 restarts it
# forever — taking the panel, every call-control route, /phonebook.xml and the
# announce WAVs with it. Fail at build time instead.
RUN pip install --no-cache-dir --break-system-packages "websockets==17.1" \
    && python3 -c "import websockets, uvicorn.protocols.websockets.websockets_impl"

COPY rootfs /

RUN chmod +x /usr/bin/switchboard-config \
    && chmod +x /usr/bin/switchboard-backup-pre \
    && chmod +x /usr/bin/switchboard-backup-post \
    && chmod +x /usr/bin/switchboard-opt \
    && chmod +x /usr/bin/switchboard-stt \
    && chmod +x /usr/bin/switchboard-tts \
    && chmod +x /usr/bin/switchboard-mwi \
    && chmod +x /var/lib/asterisk/agi-bin/switchboard-operator.agi \
    && chmod +x /var/lib/asterisk/agi-bin/switchboard-wakeup.agi \
    && chmod +x /var/lib/asterisk/agi-bin/switchboard-automation.agi \
    && chmod +x /var/lib/asterisk/agi-bin/switchboard-clock.agi \
    && chmod +x /var/lib/asterisk/agi-bin/switchboard-directory.agi \
    && chmod +x /var/lib/asterisk/agi-bin/switchboard-status.agi \
    && chmod +x /var/lib/asterisk/agi-bin/switchboard-announce.agi \
    && chmod +x /var/lib/asterisk/agi-bin/switchboard-wakeup-deliver.agi \
    && chmod +x /var/lib/asterisk/agi-bin/switchboard-assistant.agi \
    && chmod +x /usr/share/switchboard/console/console.py \
    && chmod +x /usr/share/switchboard/console-web/server.py \
    && chmod +x /usr/share/switchboard/console-ssh/server.py \
    && chmod +x /usr/share/switchboard/wakeup/scheduler.py \
    && chmod +x /etc/s6-overlay/s6-rc.d/init-switchboard/up \
    && chmod +x /etc/s6-overlay/s6-rc.d/asterisk/run \
    && chmod +x /etc/s6-overlay/s6-rc.d/whisper-server/run \
    && chmod +x /etc/s6-overlay/s6-rc.d/webui/run \
    && chmod +x /etc/s6-overlay/s6-rc.d/ha-broker/run \
    && chmod +x /etc/s6-overlay/s6-rc.d/operator-console/run \
    && chmod +x /etc/s6-overlay/s6-rc.d/console-web/run \
    && chmod +x /etc/s6-overlay/s6-rc.d/console-ssh/run \
    && chmod +x /etc/s6-overlay/s6-rc.d/wakeup-scheduler/run \
    && chmod +x /etc/s6-overlay/s6-rc.d/devhealth/run \
    && chmod +x /usr/share/switchboard/devhealth/poller.py

# /etc/asterisk belongs to root, readable by the asterisk group. Alpine's package
# hands it to the asterisk user, which let the PBX rewrite its own configuration
# (AMI UpdateConfig, "dialplan save"). switchboard-config, root under its own
# AppArmor child profile, is the only writer; it regenerates the files every boot
# as 0640 root:asterisk. tests/test_apparmor_profile.py pins this line; the
# AppArmor profile's /etc/asterisk write-lock and child profile assume it.
# Registrations survive an update or restart: Asterisk's internal database
# (astdb.sqlite3, which holds the registrar's contacts) lives in /data/state
# instead of /var/lib/asterisk in the container layer the Supervisor discards.
# The package ships its [directories] section as a template Asterisk ignores;
# its values equal the compiled defaults, so it is made live with only astdbdir
# changed. Done here, at build, because the boot pass may not write this file.
RUN sed -i -e 's|^\[directories\](!)$|[directories]|' \
        -e 's|^astdbdir => .*|astdbdir => /data/state|' /etc/asterisk/asterisk.conf \
    && grep -qx '\[directories\]' /etc/asterisk/asterisk.conf \
    && grep -qx 'astdbdir => /data/state' /etc/asterisk/asterisk.conf
RUN chown -R root:asterisk /etc/asterisk \
    && chmod -R u=rwX,g=rX,o= /etc/asterisk

# Python bytecode is compiled HERE, once, and never written at runtime. The
# AppArmor profile write-locks /usr, so a process that tried to create a
# __pycache__ there would be refused and logged — and the AGIs, running as the
# asterisk user under root-owned code, recompiled every module on every call.
# The add-on's own code compiles strictly (a syntax error fails the build); the
# stdlib pass skips the test trees that are deliberately not valid Python 3.
# Default timestamp invalidation is kept, so an edited .py is never shadowed by
# a stale .pyc.
ENV PYTHONDONTWRITEBYTECODE=1
RUN python3 -m compileall -q -j 0 /usr/share/switchboard \
    && python3 -m compileall -q -j 0 -x '/(tests?|lib2to3|idlelib)/' /usr/lib/python3.12

EXPOSE 5060/udp
EXPOSE 8099/tcp
EXPOSE 8100/tcp

# The org.opencontainers.image.* labels used to be build.yaml's `labels:`, which
# the Supervisor passed as --label. io.hass.version is the hand-bumped copy of
# config.yaml's version that the version-consistency job and tag-release.yml
# grep for; it is kept last only so a bump stays a one-line diff.
LABEL \
    io.hass.name="Switchboard" \
    io.hass.description="Asterisk PBX for analog home phones" \
    io.hass.type="addon" \
    org.opencontainers.image.title="Switchboard" \
    org.opencontainers.image.description="Asterisk PBX for analog home phones" \
    org.opencontainers.image.source="https://github.com/tesseractAZ/Switchboard" \
    io.hass.version="0.130.11"
