# Build environment of the Mooncake master shim: Ubuntu 22.04 (the simulator hosts' glibc and libstdc++) with the
# system packages Mooncake v0.3.13.post1's dependencies.sh installs on Ubuntu (its SYSTEM_PACKAGES list).
FROM ubuntu:22.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake ninja-build git wget unzip ca-certificates libibverbs-dev libgoogle-glog-dev \
    libgflags-dev libjsoncpp-dev libunwind-dev libnuma-dev libpython3-dev python3-dev libboost-all-dev libssl-dev \
    libgrpc-dev libgrpc++-dev libprotobuf-dev libyaml-cpp-dev protobuf-compiler-grpc libcurl4-openssl-dev \
    libhiredis-dev liburing-dev libjemalloc-dev libmsgpack-dev libzmq3-dev libzstd-dev libasio-dev \
    libxxhash-dev pkg-config patchelf libc6-dev libc-bin \
    && rm -rf /var/lib/apt/lists/*
