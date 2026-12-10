"""Fixed deployment boundary for the family Minecraft service."""

import json
import re
from github_source import REPOSITORY
from urllib.parse import urlsplit
from deployment_settings import bind_address, server_port, updates_url, identifier, setting

JAVA_IMAGE = "eclipse-temurin:21-jre-jammy@sha256:9e5b452b9c76fa3d7bc9b641e628ac017c100159545afc1edaba3e4787480c05"


def game_compose(service_uuid, revision, include_updates=False):
    if not re.fullmatch(r"[a-z0-9]{16,40}", service_uuid):
        raise ValueError("Invalid Coolify service identity")
    if not re.fullmatch(r"[a-f0-9]{40}", revision):
        raise ValueError("Invalid release revision")
    address, port = bind_address(), server_port()
    endpoint = urlsplit(updates_url())
    route_path = endpoint.path.rstrip('/')
    game = {
        "image": JAVA_IMAGE,
        "entrypoint": ["/bin/sh", "/server/start-server.sh"],
        "working_dir": "/server",
        "user": "1000:1000",
        "init": True,
        "restart": "unless-stopped",
        "stop_grace_period": "120s",
        "ports": [f"{address}:{port}:25565/tcp", f"{address}:{port}:25565/udp"],
        "networks": [service_uuid],
        "volumes": [
            f"/data/aethernum/releases/{revision}:/server",
            "/data/aethernum/world:/world",
            "/data/aethernum/bootstrap:/opt/runtime:ro",
            "/data/aethernum/base:/base:ro",
            "/data/aethernum/game-temp:/tmp",
        ],
        "environment": {"TZ": setting("timezone", "UTC"), "AETHERNUM_REVISION": revision},
        "mem_limit": "6g",
        "memswap_limit": "8g",
        "cpus": 4,
        "pids_limit": 512,
        "read_only": True,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "healthcheck": {
            "test": ["CMD", "java", "-Xmx32m", "-cp", "/opt/runtime/health", "MinecraftStatus"],
            "interval": "30s", "timeout": "10s", "start_period": "300s", "retries": 6,
        },
        "logging": {"driver": "json-file", "options": {"max-size": "50m", "max-file": "3"}},
        "labels": {"traefik.enable": "false", "homelab.project": "aethernum",
                   "homelab.git-revision": revision, "org.opencontainers.image.source": "https://github.com/" + REPOSITORY,
                   "org.opencontainers.image.revision": revision},
    }
    updates = {
        "image": JAVA_IMAGE,
        "entrypoint": ["java", "-Xmx64m", "-XX:ActiveProcessorCount=2", "-XX:-UsePerfData", "-m", "jdk.httpserver",
                       "-b", "0.0.0.0", "-p", "8080", "-d", "/published", "-o", "info"],
        "working_dir": "/published", "user": "1000:1000", "init": True,
        "restart": "unless-stopped", "networks": [service_uuid], "expose": ["8080"],
        "volumes": ["/data/aethernum/client-published:/published:ro", "/data/aethernum/http-temp:/tmp"],
        "mem_limit": "192m", "memswap_limit": "256m", "cpus": 1, "pids_limit": 128,
        "read_only": True, "cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"],
        "logging": {"driver": "json-file", "options": {"max-size": "10m", "max-file": "2"}},
        "labels": {
            "homelab.project": "aethernum-updates", "traefik.enable": "true",
            "traefik.docker.network": service_uuid,
            "traefik.http.routers.aethernum-updates.rule": f"Host(`{endpoint.hostname}`) && PathPrefix(`{route_path}/`)",
            "traefik.http.routers.aethernum-updates.priority": "10000",
            "traefik.http.routers.aethernum-updates.entrypoints": "https",
            "traefik.http.routers.aethernum-updates.tls": "true",
            "traefik.http.routers.aethernum-updates.tls.certresolver": "letsencrypt",
            # Reuse the existing private File Exchange access boundary. This
            # route serves only the deliberately published client subtree.
            "traefik.http.routers.aethernum-updates.middlewares": identifier("updates_middleware", "aethernum-private@docker") + ",aethernum-updates-strip",
            "traefik.http.routers.aethernum-updates.service": "aethernum-updates",
            "traefik.http.middlewares.aethernum-updates-strip.stripprefix.prefixes": route_path,
            "traefik.http.services.aethernum-updates.loadbalancer.server.port": "8080",
        },
    }
    services={"minecraft":game}
    if include_updates:services['updates']=updates
    return json.dumps({"services": services,
                       "networks": {service_uuid: {"name": service_uuid, "external": True}}}, indent=2)


def updates_compose(service_uuid):
    """Independent read-only distributor; starting it never restarts Minecraft."""
    compose=json.loads(game_compose(service_uuid,'0'*40,include_updates=True))
    compose['services']={'updates':compose['services']['updates']}
    return json.dumps(compose,indent=2)
