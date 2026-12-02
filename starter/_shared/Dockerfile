# Headless Blender 4.5.7 + agent prerequisites. Shared by every task (tools/sync.sh); fully self-contained,
# built from ubuntu + the official Blender tarball. Blender is x86-64 only, hence the platform pin.
FROM --platform=linux/amd64 ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl xz-utils python3 python3-pip \
        libxi6 libxxf86vm1 libxkbcommon0 libsm6 libgl1 libxrender1 libxfixes3 \
        libxext6 libx11-6 libgl1-mesa-dri mesa-utils libegl1 \
        ffmpeg \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Official host first, then mirrors (download.blender.org rate-limits); sha256-pinned.
ARG BLENDER_FILE=Blender4.5/blender-4.5.7-linux-x64.tar.xz
ARG BLENDER_SHA256=c15c53f4ba219fc1871f25116e4aa4f8e4d62dab24144170e5f0890e89223875
RUN for base in https://download.blender.org/release https://mirrors.ocf.berkeley.edu/blender/release https://mirror.clarkson.edu/blender/release https://ftp.halifax.rwth-aachen.de/blender/release; do \
        curl -fSL "$base/${BLENDER_FILE}" -o /tmp/blender.tar.xz && break; done \
    && echo "${BLENDER_SHA256}  /tmp/blender.tar.xz" | sha256sum -c - \
    && mkdir -p /opt/blender \
    && tar -xf /tmp/blender.tar.xz --strip-components=1 -C /opt/blender \
    && rm /tmp/blender.tar.xz \
    && ln -s /opt/blender/blender /usr/local/bin/blender

# Agent prerequisites (claude-code installs via npm at trial start).
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm procps git \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Software GL so Eevee can render without a GPU.
ENV LIBGL_ALWAYS_SOFTWARE=1 GALLIUM_DRIVER=llvmpipe MESA_GL_VERSION_OVERRIDE=4.5

WORKDIR /app
COPY assets/ /app/starting_assets/
