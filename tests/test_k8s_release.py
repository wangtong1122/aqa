"""在临时目录渲染运维清单。模拟 kubectl，不读取本机的 kubeconfig。"""

import argparse
import ipaddress
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from scripts.prepare_release import render


def release(path: Path, environment="test"):
    render(
        argparse.Namespace(
            output=path,
            environment=environment,
            registry="registry.example.com:5000/team",
            tag="20261219_1",
            pull_secret=None,
            web_registry="web.example.com/team",
            web_pull_secret="frontend-pull",
            web_node_port=31001 if environment == "test" else None,
            existing_pvc=environment == "prod",
            nfs_host="storage.example.com",
            nfs_path="/aqa/test",
            port=[443, 3306],
            cidr=[ipaddress.ip_network("192.0.2.1/32"), ipaddress.ip_network("192.0.2.2/32")],
        )
    )
    return [doc for file in path.glob("*.yaml") for doc in yaml.safe_load_all(file.read_text())]


@pytest.mark.parametrize(
    "env,control,sandbox,pull",
    [
        ("test", "aqa-test", "aqa-sandbox-test", "lingji-docker"),
        ("prod", "aqa-prod", "aqa-sandbox-prod", "cmic-harbor"),
        ("standalone", "aqa-control", "aqa-sandbox", ""),
    ],
)
def test_release_isolation(tmp_path, env, control, sandbox, pull):
    docs = release(tmp_path, env)

    def resources(kind):
        return [d for d in docs if d["kind"] == kind]

    assert {d["metadata"]["name"] for d in resources("Namespace")} == {control, sandbox}
    for d in docs:
        if d["kind"] not in ("Namespace", "PersistentVolume"):
            assert d["metadata"]["namespace"] in (control, sandbox)
    (binding,) = resources("RoleBinding")
    assert binding["metadata"]["namespace"] == sandbox
    assert binding["subjects"][0]["namespace"] == control
    policies = {p["metadata"]["name"]: p["spec"] for p in resources("NetworkPolicy")}
    peer = policies["aqa-sandbox-allow-control-plane"]["egress"][0]["to"][0]
    assert peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] == control
    rule = policies["aqa-sandbox-allow-sut-template"]["egress"][0]
    assert [p["port"] for p in rule["ports"]] == [443, 3306]
    assert len(rule["to"]) == 2
    volumes = resources("PersistentVolume")
    if env == "prod":
        assert not volumes and not resources("PersistentVolumeClaim")
    else:
        assert len(volumes) == 2 and volumes[0]["spec"]["nfs"] == volumes[1]["spec"]["nfs"]
        assert {v["spec"]["claimRef"]["namespace"] for v in volumes} == {control, sandbox}
    config = resources("ConfigMap")[0]["data"]
    assert config["AQA_K8S_SANDBOX_NAMESPACE"] == sandbox
    assert config["AQA_K8S_PULL_SECRET"] == pull
    assert config["AQA_PROXY_URL"] == f"http://aqa-provider-proxy.{control}.svc:8790"
    assert config["AQA_SANDBOX_IMAGE"] == "registry.example.com:5000/team/aqa-v2-sandbox:20261219_1"
    deployments = resources("Deployment")
    assert len(deployments) == 5
    for svc in resources("Service"):
        matches = [d for d in deployments if d["spec"]["selector"]["matchLabels"] == svc["spec"]["selector"]]
        assert len(matches) == 1
        if svc["spec"]["type"] == "NodePort":
            assert env == "test" and svc["metadata"]["name"] == "test-aqa-web-deployment"
            assert svc["spec"]["ports"][0]["nodePort"] == 31001
    for d in deployments + resources("Job"):
        pod = d["spec"]["template"]["spec"]
        container = pod["containers"][0]
        role = container["name"]
        assert container["image"].endswith(":20261219_1")
        if role == "web":
            assert container["image"].startswith("web.example.com/team/")
            assert pod["imagePullSecrets"] == [{"name": "frontend-pull"}]
            assert "envFrom" not in container
        elif pull:
            assert pod["imagePullSecrets"] == [{"name": pull}]
        if role in ("worker", "scheduler", "api"):
            assert {"configMapRef": {"name": "aqa-config"}} in container["envFrom"]
            assert pod["serviceAccountName"] == "aqa-orchestrator"
            assert ("initContainers" in pod) == (env == "standalone")
        if role in ("scheduler", "worker"):
            assert container["command"][-1] == role
            assert "livenessProbe" not in container
        if role == "scheduler":
            assert d["spec"]["replicas"] == 1 and d["spec"]["strategy"]["type"] == "Recreate"


def test_release_script_stops_before_rollout_on_failure(tmp_path, monkeypatch):
    release(tmp_path)
    kubectl = tmp_path / "kubectl"
    kubectl.write_text("""#!/bin/sh
echo "$*" >> commands
case "$*" in
  *"create -f 03-preflight.yaml"*) echo job.batch/check ;;
  *"get job.batch/check"*) echo "$CONDITION" ;;
  *"get configmap aqa-config"*) echo "registry/aqa-v2-sandbox:20261219_1" ;;
  *"get deployment/"*) echo "image:20261219_1" ;;
esac
""")
    kubectl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.delenv("BASE_URL", raising=False)
    log = tmp_path / "commands"

    def run(action, environment="test"):
        return subprocess.run(
            ["bash", tmp_path / "release.sh", action, environment, "ci-context"], check=False
        ).returncode

    assert run("deploy", "prod") != 0
    assert not log.exists()
    assert run("infra") == 0
    monkeypatch.setenv("CONDITION", "Failed")
    assert run("deploy") != 0
    assert "apply -f 04-deployments.yaml" not in log.read_text()
    monkeypatch.setenv("CONDITION", "Complete")
    assert run("deploy") == 0
    commands = log.read_text()
    assert "03-secret.example.yaml" not in commands
    assert commands.index("apply -f 04-deployments.yaml") < commands.index("apply -f 05-web.yaml")
    assert all(line.startswith("--context ci-context ") for line in commands.splitlines())
