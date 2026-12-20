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


def shared_storage(server: str, path: str, control: str, sandbox: str) -> list[dict]:
    """PVC 属于命名空间。两个静态 PV 显式指向同一专用 NFS 导出目录。"""
    manifests = []
    for namespace in (control, sandbox):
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
    class ManifestDumper(yaml.SafeDumper):
        # 发布包中的多行启动脚本保持逐行可审阅。
        def represent_scalar(self, tag, value, style=None):
            return super().represent_scalar(tag, value, style="|" if "\n" in value else style)

    file.write_text(
        yaml.dump_all(docs, Dumper=ManifestDumper, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )


# 使用 AQA 独立空间。standalone 保留原部署的资源名和 selector。
# 环境、控制面、沙箱、Deployment 前缀、默认拉取 Secret
ENVIRONMENTS = {
    "standalone": ("aqa-control", "aqa-sandbox", "", ""),
    "test": ("aqa-test", "aqa-sandbox-test", "test-", "lingji-docker"),
    "prod": ("aqa-prod", "aqa-sandbox-prod", "", "cmic-harbor"),
}


def render(args: argparse.Namespace) -> None:
    output = args.output
    control, sandbox, prefix, default_secret = ENVIRONMENTS[args.environment]
    legacy = args.environment == "standalone"
    pull = args.pull_secret or default_secret
    web_pull = args.web_pull_secret or pull
    suffix = "" if legacy else "-deployment"

    namespaces = {"aqa-control": control, "aqa-sandbox": sandbox}

    def read(name: str) -> list[dict]:
        docs = list(yaml.safe_load_all((TEMPLATES / name).read_text(encoding="utf-8")))
        for doc in docs:
            meta = doc["metadata"]
            if doc["kind"] == "Namespace":
                meta["name"] = namespaces[meta["name"]]
                meta["labels"]["app.kubernetes.io/name"] = meta["name"]
            else:
                meta["namespace"] = namespaces[meta["namespace"]]
            if doc["kind"] == "RoleBinding":
                doc["subjects"][0]["namespace"] = control
        return docs

    write_yaml(output / "00-namespaces-rbac.yaml", read("00-namespaces-rbac.yaml"))
    write_yaml(output / "02-quota-limitrange.yaml", read("02-quota-limitrange.yaml"))
    write_yaml(output / "03-secret.example.yaml", read("03-secret.example.yaml"))
    if not args.existing_pvc:
        storage = shared_storage(args.nfs_host, args.nfs_path, control, sandbox)
        write_yaml(output / "03-storage.yaml", storage)

    policies = read("01-network-policy.yaml")
    for policy in policies:
        name = policy["metadata"]["name"]
        if name == "aqa-sandbox-allow-control-plane":
            rule = policy["spec"]["egress"][0]
            peer = rule["to"][0]
            peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"] = control
            peer["podSelector"] = {
                "matchExpressions": [
                    {
                        "key": "app",
                        "operator": "In",
                        "values": [prefix + "aqa-api", prefix + "aqa-provider-proxy"],
                    }
                ]
            }
        if name == "aqa-sandbox-allow-sut-template":
            rule = policy["spec"]["egress"][0]
            rule["to"] = [{"ipBlock": {"cidr": str(net)}} for net in args.cidr]
            if args.port:
                rule["ports"] = [{"protocol": "TCP", "port": port} for port in sorted(set(args.port))]
    write_yaml(output / "01-network-policy.yaml", policies)

    def set_images(pod: dict, web: bool = False) -> None:
        secret = web_pull if web else pull
        if secret:
            pod["imagePullSecrets"] = [{"name": secret}]
        registry = (args.web_registry or args.registry) if web else args.registry
        for container in pod.get("initContainers", []) + pod["containers"]:
            image = container["image"].split(":")[0]
            container.update(image=f"{registry}/{image}:{args.tag}", imagePullPolicy="Always")

    check = read("03-preflight.yaml")
    set_images(check[0]["spec"]["template"]["spec"])
    write_yaml(output / "03-preflight.yaml", check)

    docs = read("04-deployments.yaml")
    api = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "aqa-api")
    api["spec"]["replicas"] = 2
    api_pod = api["spec"]["template"]["spec"]
    if not legacy:
        # 由一次性 Job 初始化，避免各副本在同一 NFS 目录并发复制技能。
        del api_pod["initContainers"]
    container = api_pod["containers"][0]
    settings = {env["name"]: env["value"] for env in container.pop("env")}
    settings.update(
        AQA_PROXY_URL=f"http://aqa-provider-proxy.{control}.svc:8790",
        AQA_K8S_SANDBOX_NAMESPACE=sandbox,
        AQA_SANDBOX_IMAGE=f"{args.registry}/aqa-v2-sandbox:{args.tag}",
        AQA_K8S_PULL_POLICY="Always",
        AQA_K8S_PULL_SECRET=pull,
    )
    config = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "aqa-config", "namespace": control},
        "data": settings,
    }
    container["envFrom"].append({"configMapRef": {"name": "aqa-config"}})
    for role, replicas in [("worker", 2), ("scheduler", 1)]:
        doc = deepcopy(api)
        spec = doc["spec"]
        doc["metadata"]["name"] = "aqa-" + role
        spec["replicas"] = replicas
        if role == "scheduler":
            spec["strategy"] = {"type": "Recreate"}
        worker = spec["template"]["spec"]["containers"][0]
        for field in ("ports", "livenessProbe", "readinessProbe"):
            worker.pop(field, None)
        worker.update(name=role, command=["python", "-m", "aqa.coordination.service", role])
        docs.append(doc)

    web_docs = read("05-web.yaml")
    for doc in docs + web_docs:
        meta = doc["metadata"]
        spec = doc["spec"]
        web = meta["name"] == "aqa-web"
        app = prefix + meta["name"]
        workload = app + suffix
        if doc["kind"] == "Service":
            # API、代理保持稳定的短 DNS 名，供 Nginx 和跨空间 Job 调用。
            spec["selector"] = {"app": app}
            meta["labels"] = {"app": app, "kind": "service", "workload": app + "-svc"}
            if web:
                meta["name"] = workload
                if args.web_node_port:
                    spec["type"] = "NodePort"
                    spec["ports"][0]["nodePort"] = args.web_node_port
            continue
        labels = {"app": app, "kind": "deployment", "workload": workload}
        meta.update(name=workload, labels=labels.copy())
        spec["revisionHistoryLimit"] = 3
        spec["selector"]["matchLabels"] = {"app": app}
        template = spec["template"]
        template["metadata"]["labels"] = labels
        pod = template["spec"]
        set_images(pod, web)
        pod["securityContext"]["seccompProfile"] = {"type": "RuntimeDefault"}
        if args.environment == "test":
            spec["replicas"] = 1
    write_yaml(output / "04-deployments.yaml", [config, *docs])
    write_yaml(output / "05-web.yaml", web_docs)
    # 逐行读取，不执行发布目录中的变量声明。
    info = [args.environment, control, sandbox, prefix + "aqa-", suffix, args.tag, pull, web_pull]
    (output / "release.info").write_text("\n".join(info) + "\n", encoding="utf-8")
    for name in ("README.md", "release.sh"):
        shutil.copy(TEMPLATES / name, output / name)


def prepare(args: argparse.Namespace) -> None:
    output = args.output
    output.mkdir(parents=True, exist_ok=False)

    # 正式发布只携带基础数据与存量修复脚本，不分发本地演示账号。
    for filename in ("init_data.sql", "backfill_baselines.sql"):
        shutil.copyfile(ROOT / "docs/sql" / filename, output / filename)

    # 生成按起始版本互斥的 SQL。使用固定 MySQL 方言，避免引用开发机上的数据库。
    for filename, revision in (
        ("init.sql", "head"),
        ("upgrade-from-0004.sql", "0004:head"),
        ("upgrade-from-0005.sql", "0005:head"),
        ("upgrade-from-0006.sql", "0006:head"),
        ("upgrade-from-0011.sql", "0011:head"),
        ("upgrade-from-0012.sql", "0012:head"),
        ("upgrade-from-0013.sql", "0013:head"),
    ):
        with (output / filename).open("wb") as sql:
            subprocess.run(
                [sys.executable, "-m", "aqa.cli", "db", "sql", revision],
                cwd=ROOT,
                stdout=sql,
                check=True,
                env={
                    "PYTHON_DOTENV_DISABLED": "1",
                    "AQA_DATABASE_URL": "mysql+pymysql://localhost/aqa",
                    "AQA_HOME": str(ROOT),
                },
            )

    render(args)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", required=True, help="镜像仓库及项目路径，不带协议")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--environment", choices=ENVIRONMENTS, default="standalone")
    parser.add_argument("--web-registry", help="前端独立仓库，默认与后端相同")
    parser.add_argument("--web-pull-secret")
    parser.add_argument("--web-node-port", type=int, help="运维分配的 NodePort，默认仅 ClusterIP")
    parser.add_argument("--nfs-host")
    parser.add_argument("--nfs-path")
    parser.add_argument("--existing-pvc", action="store_true", help="两个空间已有同源 aqa-data-pvc")
    parser.add_argument("--port", type=int, action="append", help="替换白名单默认 TCP 端口，可重复")
    parser.add_argument("--cidr", type=ipaddress.ip_network, required=True, action="append", help="可重复")
    parser.add_argument("--pull-secret")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.tag == "latest" or not re.fullmatch(r"[\w][\w.-]{0,127}", args.tag, re.ASCII):
        parser.error("请使用固定镜像版本，如 v2.2.0")
    for registry in (args.registry, args.web_registry):
        if registry is not None and not re.fullmatch(
            r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?(?:/[a-z0-9]+(?:[._-]+[a-z0-9]+)*)*", registry
        ):
            parser.error("镜像仓库格式应为 registry.example.com/team")
    for name in (args.pull_secret, args.web_pull_secret):
        if name is not None and not re.fullmatch(r"[a-z0-9](?:[-.a-z0-9]*[a-z0-9])?", name):
            parser.error("请指定有效的镜像拉取 Secret 名称")
    if args.existing_pvc:
        if args.nfs_host or args.nfs_path:
            parser.error("--existing-pvc 与 NFS 参数互斥")
    elif (
        not args.nfs_host
        or not args.nfs_path
        or not args.nfs_path.startswith("/")
        or not Path(args.nfs_path).parts[1:]
        or ".." in Path(args.nfs_path).parts
    ):
        parser.error("请指定 NFS 主机和 AQA 专用绝对路径，或使用 --existing-pvc")
    if any(net.prefixlen == 0 for net in args.cidr):
        parser.error("禁止全网放通，请指定被测环境和数据库网段")
    if any(not 1 <= port <= 65535 for port in args.port or []):
        parser.error("无效的 TCP 端口")
    if args.web_node_port is not None and not 30000 <= args.web_node_port <= 32767:
        parser.error("请指定 30000 到 32767 之间的已分配 NodePort")
    prepare(args)
