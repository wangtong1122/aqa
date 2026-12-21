"""直接校验运维手工应用的 YAML，不连接集群。"""

from ipaddress import ip_network
from pathlib import Path

import pytest
import yaml

K8S = Path(__file__).resolve().parents[1] / "deploy/k8s"


@pytest.fixture(params=["test", "prod"])
def manifests(request):
    directory = K8S / request.param
    docs = [doc for file in sorted(directory.glob("*.yaml")) for doc in yaml.safe_load_all(file.read_text())]
    assert all(doc["kind"] != "Secret" for doc in docs)
    return directory, docs


def test_namespaces_rbac_and_storage(manifests):
    directory, docs = manifests
    control, sandbox = {
        "test": ("aqa-test", "aqa-sandbox-test"),
        "prod": ("aqa-prod", "aqa-sandbox-prod"),
    }[directory.name]

    def resources(kind):
        return [doc for doc in docs if doc["kind"] == kind]

    assert {d["metadata"]["name"] for d in resources("Namespace")} == {control, sandbox}
    for doc in docs:
        if doc["kind"] in ("Namespace", "PersistentVolume", "PersistentVolumeClaim"):
            continue
        in_sandbox = doc["kind"] in ("Role", "RoleBinding", "ResourceQuota", "LimitRange", "NetworkPolicy")
        assert doc["metadata"]["namespace"] == (sandbox if in_sandbox else control)
    (role,) = resources("Role")
    assert {name for rule in role["rules"] for name in rule["resources"]} == {"jobs", "secrets"}
    (binding,) = resources("RoleBinding")
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "aqa-orchestrator", "namespace": control}
    ]
    assert binding["roleRef"]["name"] == resources("Role")[0]["metadata"]["name"]
    secret = yaml.safe_load((directory / "examples/aqa-secrets.example.yaml").read_text())
    assert secret["metadata"] == {"name": "aqa-secrets", "namespace": control}
    assert all(not value or "REPLACE_" in value for value in secret["stringData"].values())

    claims = {d["metadata"]["namespace"]: d for d in resources("PersistentVolumeClaim")}
    assert set(claims) == {control, sandbox}
    volumes = resources("PersistentVolume")
    assert len(volumes) == 2 and volumes[0]["spec"]["nfs"] == volumes[1]["spec"]["nfs"]
    assert {v["spec"]["claimRef"]["namespace"] for v in volumes} == {control, sandbox}
    for volume in volumes:
        spec = volume["spec"]
        claim = claims[spec["claimRef"]["namespace"]]
        assert claim["metadata"]["name"] == spec["claimRef"]["name"] == "aqa-data-pvc"
        assert claim["spec"]["volumeName"] == volume["metadata"]["name"]
        assert spec["persistentVolumeReclaimPolicy"] == "Retain"

    config = resources("ConfigMap")[0]["data"]
    assert config["AQA_PREFIX"] == "aqa_" + directory.name
    assert config["AQA_REDIS_TIMEOUT"] == "3s"
    assert config["AQA_MODEL_LIMITS"] == '{"*":8}'
    for name in ("AQA_REDIS_PASSWORD", "AQA_DATABASE_PASSWORD"):
        assert name in secret["stringData"] and name not in config
    assert "AQA_DATABASE_URL" not in config | secret["stringData"]
    for name in ("HOST", "PORT", "NAME", "USERNAME"):
        assert config["AQA_DATABASE_" + name] and "AQA_DATABASE_" + name not in secret["stringData"]
    if directory.name == "test":
        assert "AQA_REDIS_HOST" not in config and "AQA_REDIS_PORT" not in config
        ports = {int(n.split(":")[-1]) for n in config["AQA_REDIS_CLUSTER_NODES"].split(",")}
        assert ports == {7001, 7002, 7003}
    else:
        assert config["AQA_REDIS_HOST"] and "AQA_REDIS_CLUSTER_NODES" not in config
        ports = {int(config["AQA_REDIS_PORT"])}
    assert config["AQA_K8S_SANDBOX_NAMESPACE"] == sandbox
    assert config["AQA_K8S_DATA_PVC"] == "aqa-data-pvc"
    assert config["AQA_PROXY_URL"] == f"http://aqa-provider-proxy.{control}.svc:8790"
    policies = {p["metadata"]["name"]: p["spec"] for p in resources("NetworkPolicy")}
    assert set(policies["aqa-sandbox-default-deny"]["policyTypes"]) == {"Ingress", "Egress"}
    peer = policies["aqa-sandbox-allow-control-plane"]["egress"][0]["to"][0]
    assert peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] == control
    assert set(peer["podSelector"]["matchExpressions"][0]["values"]) == {
        svc["spec"]["selector"]["app"]
        for svc in resources("Service")
        if svc["metadata"]["name"] in ("aqa-api", "aqa-provider-proxy")
    }
    egress = policies["aqa-sandbox-allow-sut-template"]["egress"]
    assert ports.isdisjoint({p["port"] for rule in egress for p in rule["ports"]})
    for rule in egress:
        assert rule["ports"]
        assert all(ip_network(target["ipBlock"]["cidr"]).prefixlen for target in rule["to"])


def test_workloads_and_services(manifests):
    directory, docs = manifests
    config = next(d["data"] for d in docs if d["kind"] == "ConfigMap")
    pull = {"test": "lingji-docker", "prod": "cmic-harbor"}[directory.name]
    assert config["AQA_K8S_PULL_SECRET"] == pull
    images = {"sandbox": config["AQA_SANDBOX_IMAGE"]}
    deployments = {}
    for doc in docs:
        if doc["kind"] not in ("Deployment", "Job"):
            continue
        spec = doc["spec"]
        pod = spec["template"]["spec"]
        container = pod["containers"][0]
        role = container["name"]
        images[role] = container["image"]
        assert pod["imagePullSecrets"] == [{"name": pull}]
        if role in ("preflight", "api", "provider-proxy", "worker", "scheduler"):
            assert {"configMapRef": {"name": "aqa-config"}} in container["envFrom"]
            assert {"secretRef": {"name": "aqa-secrets"}} in container["envFrom"]
        assert all(m.get("subPath") != ".aqa" for m in container.get("volumeMounts", []))
        if role == "provider-proxy":
            assert "volumes" not in pod
            assert container["readinessProbe"]["httpGet"]["path"] == "/ready"
            assert container["livenessProbe"]["httpGet"]["path"] == "/health"
        if doc["kind"] == "Job":
            assert pod["automountServiceAccountToken"] is False
            if role == "preflight":
                assert doc["metadata"]["generateName"] == "aqa-preflight-"
            else:
                assert role == "migrate" and doc["metadata"]["name"] == "aqa-migrate-job"
                assert spec["backoffLimit"] == 0 and pod["restartPolicy"] == "Never"
                assert 0 < spec["activeDeadlineSeconds"] < spec["ttlSecondsAfterFinished"]
                assert container["workingDir"] == "/opt/aqa"
                assert container["command"] == ["alembic", "upgrade", "head"]
                assert "envFrom" not in container
                fields = {item["name"]: item["valueFrom"] for item in container["env"]}
                assert set(fields) == {"AQA_DATABASE_" + n for n in ("HOST", "PORT", "NAME", "USERNAME", "PASSWORD")}
                for name, ref in fields.items():
                    if name.endswith("_PASSWORD"):
                        assert ref == {"secretKeyRef": {"name": "aqa-secrets", "key": name}}
                    else:
                        assert ref == {"configMapKeyRef": {"name": "aqa-config", "key": name}}
            continue
        labels = spec["template"]["metadata"]["labels"]
        assert spec["selector"]["matchLabels"].items() <= labels.items()
        deployments[labels["app"]] = container
        assert spec["replicas"] == (1 if directory.name == "test" or role == "scheduler" else 2)
        if role == "web":
            assert "envFrom" not in container
        if role in ("worker", "scheduler", "api"):
            assert {"configMapRef": {"name": "aqa-config"}} in container["envFrom"]
            assert pod["serviceAccountName"] == "aqa-orchestrator"
        if role in ("scheduler", "worker"):
            assert container["command"] == ["python", "-m", "aqa.coordination.service", role]
            assert "livenessProbe" not in container
        if role == "scheduler":
            assert spec["strategy"]["type"] == "Recreate"

    assert set(images) == {
        "sandbox",
        "migrate",
        "preflight",
        "api",
        "worker",
        "scheduler",
        "provider-proxy",
        "web",
    }
    assert (
        images["api"] == images["worker"] == images["scheduler"] == images["preflight"] == images["migrate"]
    )
    assert len({image.rsplit(":", 1)[-1] for image in images.values()}) == 1
    for component in ("api", "web", "sandbox", "provider-proxy"):
        assert images[component].rsplit("/", 1)[-1].split(":")[0] == f"aqa-{component}"
    assert len(deployments) == 5
    services = [d["spec"] for d in docs if d["kind"] == "Service"]
    assert len(services) == 3
    for service in services:
        container = deployments[service["selector"]["app"]]
        port = container["ports"][0]
        assert service["ports"][0]["targetPort"] in (port["containerPort"], port.get("name"))
        assert "livenessProbe" in container and "readinessProbe" in container
