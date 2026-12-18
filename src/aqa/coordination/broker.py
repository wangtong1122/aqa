"""RocketMQ 5 Proxy 适配器。消息只携带调度索引，任务参数永远从平台库读取。"""

import json
import os

TOPICS = ("SOURCE", "ANALYSIS", "AGENT", "EXECUTION", "REPORT", "NOTIFICATION")


def topic(workflow):
    category = {
        "source_index": "SOURCE",
        "rule_extraction": "ANALYSIS",
        "test_execution": "EXECUTION",
        "exploration": "EXECUTION",
        "report": "REPORT",
        "notification": "NOTIFICATION",
    }.get(workflow, "AGENT")
    return f"{os.environ['AQA_PREFIX']}_{category}"


def connect(producer=False):
    from rocketmq import ClientConfiguration, Credentials, FilterExpression, Producer, SimpleConsumer

    prefix = os.environ["AQA_PREFIX"]
    topics = [f"{prefix}_{t}" for t in TOPICS]
    config = ClientConfiguration(
        os.environ["AQA_MQ_ENDPOINT"], Credentials(os.getenv("AQA_MQ_AK", ""), os.getenv("AQA_MQ_SK", ""))
    )
    tls = os.getenv("AQA_MQ_TLS", "0") == "1"
    if producer:
        client = Producer(config, topics=topics, tls_enable=tls)
    else:
        client = SimpleConsumer(
            config,
            prefix + "_WORKERS",
            {t: FilterExpression() for t in topics},
            await_duration=2,
            tls_enable=tls,
        )
    client.startup()
    return client


def send(client, name, task_id, generation):
    from rocketmq import Message

    msg = Message()
    msg.topic = name
    msg.keys = task_id
    msg.body = json.dumps({"task_id": task_id, "generation": generation}).encode()
    return client.send(msg)
