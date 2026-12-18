"""生成供运维审核的版本目录。只写本地文件，不访问集群，不读取真实密钥。"""

import argparse
import ipaddress
import re
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "deploy/k8s"


def shared_storage(server: str, path: str) -> list[dict]:
    """PVC 属于命名空间。两个静态 PV 显式指向同一专用 NFS 导出目录。"""
    manifests = []
    for namespace in ("aqa-control", "aqa-sandbox"):
        volume = f"{namespace}-data"
        claim = "aqa-data-pvc"
        options = {"storageClassName": "", "accessModes": ["ReadWriteMany"]}
        manifests.extend(
            [
                {
                    "apiVersion": "v1",
                    "kind": "PersistentVolume",
                    "metadata": {"name": volume},
                    "spec": {
                        **options,
                        "capacity": {"storage": "50Gi"},
                        "persistentVolumeReclaimPolicy": "Retain",
                        "claimRef": {"name": claim, "namespace": namespace},
                        "nfs": {"server": server, "path": path},
                    },
                },
                {
                    "apiVersion": "v1",
                    "kind": "PersistentVolumeClaim",
                    "metadata": {"name": claim, "namespace": namespace},
                    "spec": {**options, "volumeName": volume, "resources": {"requests": {"storage": "50Gi"}}},
                },
            ]
        )
    return manifests


def write_yaml(file: Path, docs: list[dict]) -> None:
    file.write_text(yaml.safe_dump_all(docs, sort_keys=False, allow_unicode=True), encoding="utf-8")


def prepare(args: argparse.Namespace) -> None:
    output = args.output
    output.mkdir(parents=True, exist_ok=False)
    for name in (
        "00-namespaces-rbac.yaml",
        "02-quota-limitrange.yaml",
        "03-secret.example.yaml",
        "README.md",
    ):
        shutil.copyfile(TEMPLATES / name, output / name)
    write_yaml(output / "03-storage.yaml", shared_storage(args.nfs_host, args.nfs_path))

    policies = list(yaml.safe_load_all((TEMPLATES / "01-network-policy.yaml").read_text()))
    sut = next(doc for doc in policies if doc["metadata"]["name"] == "aqa-sandbox-allow-sut-template")
    sut["spec"]["egress"][0]["to"] = [{"ipBlock": {"cidr": str(net)}} for net in args.cidr]
    write_yaml(output / "01-network-policy.yaml", policies)

    deployments = list(yaml.safe_load_all((TEMPLATES / "04-deployments.yaml").read_text()))
    for doc in deployments:
        if doc["kind"] != "Deployment":
            continue
        pod = doc["spec"]["template"]["spec"]
        if args.pull_secret:
            pod["imagePullSecrets"] = [{"name": args.pull_secret}]
        for container in pod.get("initContainers", []) + pod["containers"]:
            image = container["image"].split(":")[0]
            container["image"] = f"{args.registry}/{image}:{args.tag}"
            if container["name"] == "api":
                for env in container["env"]:
                    if env["name"] == "AQA_SANDBOX_IMAGE":
                        env["value"] = f"{args.registry}/aqa-v2-sandbox:{args.tag}"
                if args.pull_secret:
                    container["env"].append({"name": "AQA_K8S_PULL_SECRET", "value": args.pull_secret})
    if args.queue != "local":
        api = next(
            doc for doc in deployments if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "aqa-api"
        )
        api["spec"]["replicas"] = 2
        container = api["spec"]["template"]["spec"]["containers"][0]
        container["env"].append({"name": "AQA_QUEUE", "value": args.queue})
        if args.queue == "rocketmq":
            connection = {"secretRef": {"name": "aqa-coordination"}}
            container["envFrom"].append(connection)
            proxy = next(
                doc
                for doc in deployments
                if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "aqa-provider-proxy"
            )
            proxy_env = proxy["spec"]["template"]["spec"]["containers"][0]["env"]
            for field in ("AQA_REDIS_URL", "AQA_PREFIX", "AQA_MODEL_LIMITS"):
                proxy_env.append(
                    {"name": field, "valueFrom": {"secretKeyRef": {"name": "aqa-coordination", "key": field}}}
                )
            write_yaml(
                output / "03-coordination.example.yaml",
                [
                    {
                        "apiVersion": "v1",
                        "kind": "Secret",
                        "type": "Opaque",
                        "metadata": {"name": "aqa-coordination", "namespace": "aqa-control"},
                        "stringData": {
                            "AQA_PREFIX": "AQA_TEST",
                            "AQA_MODEL_LIMITS": '{"*":8}',
                            "AQA_REDIS_URL": "redis://REPLACE_HOST:6379/0",
                            "AQA_MQ_ENDPOINT": "REPLACE_PROXY:8081",
                            "AQA_MQ_AK": "",
                            "AQA_MQ_SK": "",
                            "AQA_MQ_TLS": "0",
                        },
                    }
                ],
            )
        for role, replicas in [("worker", 2), ("scheduler", 1)]:
            doc = deepcopy(api)
            spec = doc["spec"]
            name = "aqa-" + role
            doc["metadata"].update(name=name, labels={"app": name})
            spec["selector"]["matchLabels"] = {"app": name}
            spec["template"]["metadata"]["labels"] = {"app": name}
            spec["replicas"] = replicas
            worker = spec["template"]["spec"]["containers"][0]
            for field in ("ports", "livenessProbe", "readinessProbe"):
                worker.pop(field, None)
            worker.update(name=role, command=["python", "-m", "aqa.coordination.service", role])
            deployments.append(doc)
    write_yaml(output / "04-deployments.yaml", deployments)

    # 生成按起始版本互斥的 SQL。使用固定 MySQL 方言，避免引用开发机上的数据库。
    for filename, revision in (
        ("init.sql", "head"),
        ("upgrade-from-0004.sql", "0004:head"),
        ("upgrade-from-0005.sql", "0005:head"),
        ("upgrade-from-0006.sql", "0006:head"),
        ("upgrade-from-0011.sql", "0011:head"),
    ):
        with (output / filename).open("wb") as sql:
            subprocess.run(
                [sys.executable, "-m", "aqa.cli", "db", "sql", revision],
                cwd=ROOT,
                stdout=sql,
                check=True,
                env={"AQA_DATABASE_URL": "mysql+pymysql://localhost/aqa", "AQA_HOME": str(ROOT)},
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", required=True, help="镜像仓库及项目路径，不带协议")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--nfs-host", required=True)
    parser.add_argument("--nfs-path", required=True)
    parser.add_argument("--cidr", type=ipaddress.ip_network, required=True, action="append", help="可重复")
    parser.add_argument("--pull-secret")
    parser.add_argument("--queue", choices=["local", "mysql", "rocketmq"], default="local")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.tag == "latest" or not re.fullmatch(r"[\w][\w.-]{0,127}", args.tag, re.ASCII):
        parser.error("请使用固定镜像版本，如 v2.2.0")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._:/-]*[a-z0-9]", args.registry) or "://" in args.registry:
        parser.error("镜像仓库格式应为 registry.example.com/team")
    if not args.nfs_path.startswith("/") or args.nfs_path == "/":
        parser.error("请指定 AQA 专用 NFS 绝对路径")
    prepare(args)
