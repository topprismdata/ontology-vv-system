FROM eclipse-temurin:17-jre-noble

ENV JENA_VERSION=5.2.0 \
    JENA_SHA512=9a66044573ca269c0a9a1191fe7a8e1925f2d77e2e0bdadddd68616a1bafed1d9819c0b2988dd03614ec778a3882ccb091d825976fc0837406916f9f001b701c \
    ROBOT_VERSION=1.9.7 \
    ROBOT_JAVA_ARGS="-Xmx4G" \
    JENA_HOME=/opt/apache-jena \
    PATH="/opt/apache-jena/bin:/opt/robot:${PATH}"

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-yaml curl make ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# Install Apache Jena CLI with official SHA-512 verification
RUN curl -fsSL "https://archive.apache.org/dist/jena/binaries/apache-jena-${JENA_VERSION}.tar.gz" -o /tmp/jena.tar.gz && \
    echo "${JENA_SHA512}  /tmp/jena.tar.gz" | sha512sum -c - && \
    mkdir -p /opt && tar -xzf /tmp/jena.tar.gz -C /opt && \
    mv "/opt/apache-jena-${JENA_VERSION}" "${JENA_HOME}" && \
    rm /tmp/jena.tar.gz

# Install ROBOT JAR with deterministic local launcher
RUN mkdir -p /opt/robot && \
    curl -fsSL "https://github.com/ontodev/robot/releases/download/v${ROBOT_VERSION}/robot.jar" -o /opt/robot/robot.jar && \
    printf '#!/bin/sh\nexec java ${ROBOT_JAVA_ARGS:--Xmx4G} -jar /opt/robot/robot.jar "$@"\n' > /opt/robot/robot && \
    chmod +x /opt/robot/robot

# Pin verified ROBOT v1.9.7 SHA-256 and silence Log4j2 status stdout under --network none
ENV ROBOT_SHA256=91890c2e83d0f092dd08731376f154b36610544cfbe8685337a1bf7244ccaa2d \
    JVM_ARGS="-Dlog4j2.statusLoggerLevel=OFF"

RUN echo "${ROBOT_SHA256}  /opt/robot/robot.jar" | sha256sum -c - && \
    python3 -c "import sys, yaml; assert sys.version_info >= (3, 11), sys.version" && \
    riot --version && arq --version && shacl --version && robot --version

WORKDIR /workspace
