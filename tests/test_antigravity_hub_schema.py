"""Decode with field descriptors recovered from Hub, independent of encoder tables."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.antigravity_telemetry import encode_log_request
from src.antigravity_telemetry_schema import MESSAGES, encode_message, hub_generation_event, hub_generation_events

SCHEMA = json.loads((Path(__file__).parent / 'fixtures/hub_2_31_2_generation_schema.json').read_text())


def varint(data, pos):
    value, shift = 0, 0
    while True:
        byte = data[pos]
        pos += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, pos
        shift += 7


def decode(name, data):
    fields = {f['number']: f for f in SCHEMA[name]}
    result, pos = {}, 0
    while pos < len(data):
        tag, pos = varint(data, pos)
        field = fields[tag >> 3]  # reject unknown field numbers
        wire = tag & 7
        if wire == 0:
            value, pos = varint(data, pos)
        else:
            assert wire == 2
            size, pos = varint(data, pos)
            raw = data[pos:pos+size]
            pos += size
            if name == 'LogEvent' and field['name'] == 'source_extension':
                assert field['type'] == 12  # bytes containing the source-specific extension
                value = decode('JetskiTelemetryExtension', raw)
            elif field['type'] == 11:
                nested = field['type_name'].split('.')[-1]
                # CLI 1.5.20 把 LogEvent.11 用作 event_type(int)，hub 2.31.2 同一
                # 编号是 CortexTrajectory 消息；两套结构并存，遇到未定义的子类型
                # 就保留原始字节，不做强行解码。
                value = decode(nested, raw) if nested in SCHEMA else raw
            elif field['type'] == 9:
                value = raw.decode()
            else:
                value, offset = [], 0
                while offset < len(raw):
                    integer, offset = varint(raw, offset)
                    value.append(integer)
        if field['name'] == 'log_event':
            result.setdefault('log_event', []).append(value)
        else:
            result[field['name']] = value
    return result


def snapshot():
    return SimpleNamespace(user_agent='antigravity/hub/2.31.2 (aidev_client; os_type=linux; arch=amd64; cl=1019359392)')


def test_wire_fields_agree_with_recovered_hub_descriptors():
    # tier(22)/country(25) 是 2026-12-01 对 agy CLI 1.5.20 的 mitm 实抓新增字段，
    # hub 2.31.2 的 descriptor 里没有，不能拿它反向校验。
    cli_only = {'tier', 'country', 'event_type', 'request_context', 'step_context',
                'trajectory_context', 'error_event', 'message_delivery', 'snapshot'}
    for name, fields in MESSAGES.items():
        if name not in SCHEMA:
            # RequestContext / InstallInfo / StepContext / MessageDelivery 是 CLI
            # 实抓新增的子消息，hub 2.31.2 descriptor 里没有同名定义。
            continue
        recovered = {f['name']: f for f in SCHEMA[name]}
        for field, (number, kind) in fields.items():
            if field not in recovered and field in cli_only:
                continue
            actual = recovered[field]
            assert actual['number'] == number
            if kind == 'str':
                assert actual['type'] == 9
            elif kind == 'int':
                assert actual['type'] in (3, 4, 5, 8, 13, 14)
            elif kind == 'packed':
                assert actual['type'] in (3, 4, 5, 13)
            elif name == 'LogEvent' and field == 'source_extension':
                assert actual['type'] == 12
            elif kind not in ('int', 'packed'):
                assert actual['type_name'].split('.')[-1] == kind.removesuffix('[]')


def test_generation_uses_hub_payload_and_excludes_local_or_injected_fields():
    event = {'implementation': 'gcli2api', 'event_name': 'gateway_generation_finished',
             'event_id': 'LOCAL-ONLY-ID', 'session_id': 'LOCAL-ONLY-SESSION',
             'installation_id': 'LOCAL-ONLY-INSTALL', 'request_id': 'LOCAL-ONLY-REQUEST',
             'model_id': 'gemini-test', 'response_model': 'gemini-test-version',
             'response_id': 'actual-response', 'cascade_id': 'cascade-a', 'trajectory_id': 'trajectory-a',
             'last_step_index': '7', 'promptTokenCount': 21, 'candidatesTokenCount': 3,
             'thoughtsTokenCount': 4, 'cachedContentTokenCount': 2,
             'prompt': 'PRIVATE PROMPT', '_delivery': {'enqueued_at': 1234, 'send_ms': 42},
             '_wire': {'malicious': 'INJECTED'}}
    body = encode_log_request(snapshot(), event)
    for forbidden in (b'gcli2api', b'implementation', b'gateway_generation_finished', b'LOCAL-ONLY',
                      b'PRIVATE', b'INJECTED', b'send_ms', b'enqueued_at'):
        assert forbidden not in body
    decoded = decode('LogRequest', body)
    assert decoded['client_info'] == {'client_type': 16}
    assert decoded['log_source'] == 2747
    # 每条生成按 CLI 形态展开 5 类事件；步骤响应是 event_type=11 的那条。
    event = next(e for e in decoded['log_event'] if e.get('event_code') == 11)
    assert event['event_time_ms'] == 1234000
    extension = event['source_extension']
    assert {k: extension[k] for k in ('ide_name','ide_version','os','arch','product_name','is_redacted')} == {
        'ide_name':'antigravity','ide_version':'2.31.2','os':'linux','arch':'amd64','product_name':'cli','is_redacted':1}
    assert 'analytics_event_metadata' not in extension
    generator = extension['cortex_generator_metadata']
    assert generator['cascade_id'] == 'cascade-a' and generator['trajectory_id'] == 'trajectory-a'
    assert generator['plan_model'] == 'gemini-test'
    step = generator['generator_metadata']
    assert step['step_indices'] == [7]
    assert step['chat_model']['response_model'] == 'gemini-test-version'
    assert step['chat_model']['usage'] == {'input_tokens':21,'output_tokens':7,
        'response_output_tokens':3,'thinking_output_tokens':4,'cache_read_tokens':2,'response_id':'actual-response'}


def test_unknown_model_enums_and_hub_execution_state_are_not_fabricated():
    body = encode_log_request(snapshot(), {'model_id': 'unmapped-model', 'promptTokenCount': -1,
                                         'last_step_index': '-1'})
    generator = decode('LogRequest', body)['log_event'][0]['source_extension']['cortex_generator_metadata']
    assert generator.get('plan_model') == 'unmapped-model'
    # 未映射模型不得伪造 model_enum/执行状态；trajectory/cascade 来自真实请求。
    assert 'generator_metadata' not in generator or generator['generator_metadata'].get('chat_model') == {}
    with pytest.raises(KeyError):
        encode_message('JetskiTelemetryExtension', {'implementation':'gcli2api'})


def test_preview_structure_matches_wire_and_each_batched_account_event():
    events = [{'cascade_id':f'c-{i}', 'trajectory_id':f't-{i}'} for i in range(3)]
    decoded = decode('LogRequest', encode_log_request(snapshot(), events))
    # 每次生成展开 3 条事件（步骤响应/投递/模型元数据），对应 CLI 实抓的多事件形态。
    # 每次生成 5 类事件（10 请求 / 12 轨迹 / 2 模型 / 11 步骤 / 37 投递）。
    assert len(decoded['log_event']) == 15
    for index, source in enumerate(events):
        sent = decoded['log_event'][index * 5]['source_extension']
        expected = hub_generation_events(snapshot(), source)[0]['source_extension']
        # hub descriptor 把 extension.11 当 CortexTrajectory，CLI 用 RequestContext，
        # 该字段在 hub 视角下解成原始字节；只比对两边共有的身份标量。
        for key in ('ide_name', 'ide_version', 'os', 'arch', 'product_name', 'is_redacted'):
            assert sent.get(key) == expected.get(key)


def test_cli_event_carries_tier_country_and_cli_product_name():
    """CLI 1.5.20 实抓：22 订阅层级、25 出口国家、27 product_name=cli。"""
    from src.antigravity_telemetry_schema import hub_generation_event, encode_message

    class Snapshot:
        user_agent = ("antigravity/cli/1.5.20 (aidev_client; os_type=linux; arch=amd64; "
                      "cl=1031873201; auth_method=consumer)")

    event = hub_generation_event(
        Snapshot(),
        {"cascade_id": "cascade-a", "trajectory_id": "trajectory-a",
         "tier": "g1-pro-tier", "country": "jp"},
    )
    ext = event["source_extension"]
    assert ext["product_name"] == "cli"
    assert ext["ide_version"] == "1.5.20"
    assert ext["tier"] == "g1-pro-tier"
    assert ext["country"] == "JP"

    body = encode_message("LogRequest", {
        "client_info": {"client_type": 16},
        "log_source": 2747,
        "log_event": [dict(event, event_time_ms=1234)],
        "request_time_ms": 1234,
    })
    assert b"cli" in body and b"g1-pro-tier" in body and b"JP" in body


def test_generation_expands_to_cli_event_types():
    """一次生成展开为 11/37/2 三条事件，且安装 UUID 落在 6.11.6.3。"""
    from src.antigravity_telemetry_schema import hub_generation_events

    class Snapshot:
        user_agent = ("antigravity/cli/1.5.20 (aidev_client; os_type=linux; arch=amd64; "
                      "cl=1031873201; auth_method=consumer)")
        installation_id = "2146de0fe6f946fbb9871901313723ba"

    events = hub_generation_events(Snapshot(), {
        "cascade_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "trajectory_id": "11111111-2222-3333-4444-555555555555",
        "model_id": "gemini-2.5-flash-lite",
        "last_step_index": "0",
        "promptTokenCount": 10, "candidatesTokenCount": 3, "thoughtsTokenCount": 2,
        "http_status": 200,
    })
    assert [e["event_type"] for e in events] == [10, 12, 2, 11, 37]
    install = events[0]["source_extension"]["request_context"]["install"]
    assert install["installation_uuid"] == "2146de0f-e6f9-46fb-b987-1901313723ba"
    assert install["project_name"] == "default-cli-project"
    step_event = next(e for e in events if e["event_type"] == 11)
    usage = step_event["source_extension"]["cortex_generator_metadata"]["generator_metadata"]["chat_model"]["usage"]
    assert usage["input_tokens"] == 10 and usage["output_tokens"] == 5
    delivery = next(e for e in events if e["event_type"] == 37)
    assert delivery["source_extension"]["message_delivery"]["channel"] == "message_delivery"
