"""G014: the image and manifests start `apuq serve` the way its CLI and the app expect."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from apuq.cli import build_parser
from apuq.http import create_app

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"


def dockerfile_cmd() -> list[str]:
    text = (ROOT / "Dockerfile").read_text()
    (line,) = [ln for ln in text.splitlines() if ln.startswith("CMD ")]
    return json.loads(line[len("CMD "):])  # exec form, so no shell sits in front of the server


def manifest(name: str) -> dict:
    return yaml.safe_load((DEPLOY / name).read_text())


def container() -> dict:
    (c,) = manifest("deployment.yaml")["spec"]["template"]["spec"]["containers"]
    return c


def test_dockerfile_cmd_parses_with_apuq_serve():
    cmd = dockerfile_cmd()
    assert cmd[0] == "serve"
    args = build_parser().parse_args(cmd)  # an unknown flag exits here
    assert (args.command, args.db, args.tokens, args.host, args.port) == (
        "serve", "/data/apuq.db", "/etc/apuq/tokens.json", "0.0.0.0", 8080)
    text = (ROOT / "Dockerfile").read_text()
    assert text.startswith("# ") and "FROM gcr.io/distroless/python3-debian12@sha256:" in text
    assert 'ENTRYPOINT ["/usr/bin/python3.11", "-m", "apuq"]' in text
    assert re.search(r"^USER 10001$", text, re.M)  # not root


def test_deployment_runs_the_same_command_with_its_mounts():
    c = container()
    assert c["args"] == dockerfile_cmd()
    mounts = {m["name"]: m for m in c["volumeMounts"]}
    assert mounts["data"]["mountPath"] == "/data"
    assert mounts["tokens"]["mountPath"] == "/etc/apuq" and mounts["tokens"]["readOnly"]
    assert c["ports"] == [{"name": "http", "containerPort": 8080}]
    paths = {r.path for r in create_app(":memory:", {"0" * 64: "x"}).routes}
    for probe in ("readinessProbe", "livenessProbe"):
        assert c[probe]["httpGet"] == {"path": "/healthz", "port": "http"}
        assert "/healthz" in paths


def test_deployment_is_one_nonroot_replica_on_the_pvc_with_the_secret():
    d = manifest("deployment.yaml")
    spec = d["spec"]["template"]["spec"]
    assert d["spec"]["replicas"] == 1 and d["spec"]["strategy"]["type"] == "Recreate"
    assert spec["securityContext"]["runAsNonRoot"] is True
    assert container()["securityContext"]["readOnlyRootFilesystem"] is True
    volumes = {v["name"]: v for v in spec["volumes"]}
    assert volumes["data"]["persistentVolumeClaim"]["claimName"] == manifest("pvc.yaml")[
        "metadata"]["name"]
    assert volumes["tokens"]["secret"]["secretName"] == "apuq-tokens"
    assert volumes["tokens"]["secret"]["items"] == [{"key": "tokens.json", "path": "tokens.json"}]
    assert container()["image"] == "REGISTRY/apuq:<sha>"  # placeholder until the registry is named


def test_manifests_use_the_namespace_placeholder_and_carry_no_secret_value():
    for name in ("deployment.yaml", "service.yaml", "pvc.yaml"):
        m = manifest(name)
        assert m["metadata"]["namespace"] == "NAMESPACE", name  # the operator sets it (deploy/README.md)
        assert m["kind"] != "Secret", name
        assert not re.search(r"^\s*(data|stringData):", (DEPLOY / name).read_text(), re.M), name
    svc = manifest("service.yaml")
    assert svc["spec"]["type"] == "ClusterIP"
    assert svc["spec"]["selector"] == manifest("deployment.yaml")["spec"]["selector"]["matchLabels"]
    assert svc["spec"]["ports"][0]["targetPort"] == "http"


def test_old_redundant_apuq_argument_is_rejected():
    import pytest
    with pytest.raises(SystemExit) as error:
        build_parser().parse_args(["apuq", *dockerfile_cmd()])
    assert error.value.code == 2
