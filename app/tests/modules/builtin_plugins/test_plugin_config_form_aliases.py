"""配置表单与保存接口使用同一条 Pydantic 输入路径。"""

import tomllib

import httpx
import pytest
import tomlkit
from pydantic import AliasChoices, AliasPath, BaseModel, Field

from test_dashboard_api import _login, _start_panel

# 六种输入声明写法各自对应一条 Pydantic 取值路径；面板每个容器只起一次，
# 串起来逐个写法断言（断言强度与逐个参数化完全一致，只是省掉重复的起服务开销）。
KINDS = ("alias", "validation_alias", "choices", "path", "negative", "same")


def _model(kind: str):
    declarations = {
        "alias": {"alias": "seconds"},
        "validation_alias": {"validation_alias": "seconds"},
        "choices": {"validation_alias": AliasChoices("seconds", AliasPath("payload", 0, "entry"))},
        "path": {"validation_alias": AliasPath("payload", 0, "entry")},
        "negative": {"validation_alias": AliasPath("payload", -1, "entry")},
        "same": {"alias": "interval"},
    }

    class Nested(BaseModel):
        interval: int = Field(60, **declarations[kind])

    class Config(BaseModel):
        nested: Nested | None = None
        rows: list[Nested] = []

    return Config


def _stored(container: str, kind: str) -> dict:
    item = (
        {"payload": [{"entry": 30, "retained": "原有成员"}]}
        if kind in {"path", "choices", "negative"}
        else {"interval" if kind == "same" else "seconds": 30}
    )
    return {container: [item] if container == "rows" else item}


@pytest.mark.parametrize("container", ["nested", "rows"])
async def test_edit_and_save_nested_input_alias(tmp_path, monkeypatch, container):
    server, control, base, _ = await _start_panel(tmp_path)
    path = control.plugin_config_path("demo")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        token, csrf = await _login(base)
        headers = {"X-Token": token, "X-CSRF-Token": csrf}
        async with httpx.AsyncClient(trust_env=False) as client:
            for kind in KINDS:
                config_model = _model(kind)
                monkeypatch.setattr(control, "config_model", lambda name, model=config_model: model)
                path.write_text(tomlkit.dumps(_stored(container, kind)), encoding="utf-8")

                read = await client.get(base + "/api/plugins/demo/config", headers=headers)
                assert read.status_code == 200, (kind, read.text)
                document = read.json()
                parent = next(field for field in document["schema"] if field["name"] == container)
                children = parent["items"][0]["fields"] if container == "rows" else parent["fields"]
                descriptor = children[0]
                assert descriptor["value"] == 30, kind
                submitted = document["config"]
                node = submitted
                for part in descriptor["path"][:-1]:
                    node = node[int(part)] if isinstance(node, list) else node[part]
                node[descriptor["path"][-1]] = 15
                saved = await client.post(
                    base + "/api/plugins/demo/config",
                    headers=headers,
                    json={"config": submitted, "revision": document["revision"]},
                )
                assert saved.status_code == 200, (kind, saved.text)
                actual = tomllib.loads(path.read_text(encoding="utf-8"))
                assert actual == submitted, kind
                parsed = config_model.model_validate(actual)
                current = parsed.rows[0] if container == "rows" else parsed.nested
                assert current.interval == 15, kind
    finally:
        await server.stop()
