import asyncio

import httpx

from aqa.context.code_map_collector import _probe_openapi_specs
from aqa.context.contracts import contract_scope


async def test_parallel_agents_reuse_contracts_in_separate_directories(tmp_path, monkeypatch):
    urls = {"web": "https://app.test", "duplicate": "https://app.test/", "other": "https://other.test"}
    calls = []

    def fake_get(url, **_kwargs):
        calls.append(url)
        return httpx.Response(200, json={"openapi": "3.0.0", "paths": {"/order": {}}})

    monkeypatch.setattr(httpx, "get", fake_get)
    with contract_scope():
        results = await asyncio.gather(
            *(asyncio.to_thread(_probe_openapi_specs, urls, ["app.test"], tmp_path / str(i)) for i in range(4))
        )
        assert calls == ["https://app.test/openapi.json"]
        for i, (specs, probes) in enumerate(results):
            assert len(specs) == 1 and len(probes) == 2
            assert (tmp_path / str(i) / specs[0]["file"]).is_file()
        _probe_openapi_specs(urls, ["app.test"], tmp_path, True)
        assert len(calls) == 2
    _probe_openapi_specs(urls, ["app.test"], tmp_path)
    assert len(calls) == 3


def test_connection_failure_does_not_retry_other_paths(tmp_path, monkeypatch):
    calls = []

    def offline(url, **_kwargs):
        calls.append(url)
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(httpx, "get", offline)
    specs, probes = _probe_openapi_specs({"web": "https://app.test"}, ["app.test"], tmp_path)
    assert not specs and not probes[0]["ok"]
    assert len(calls) == 1
