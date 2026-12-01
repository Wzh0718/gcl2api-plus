"""Observed Hub 2.31.2 generation schema; see docs/antigravity-hub-wire-schema.md.

Only declared fields can be encoded. Local event IDs, implementation labels,
HTTP outcomes and delivery diagnostics are not part of this wire format.
"""
import re
import time
from copy import deepcopy

# (field number, scalar type or nested message name).
MESSAGES = {
    'ClientInfo': {'client_type': (1, 'int')},
    'LogRequest': {'client_info': (1, 'ClientInfo'), 'log_source': (2, 'int'),
                   'log_event': (3, 'LogEvent[]'), 'request_time_ms': (4, 'int')},
    'LogEvent': {'event_time_ms': (1, 'int'), 'source_extension': (6, 'JetskiTelemetryExtension'),
                 'event_type': (11, 'int')},
    'JetskiTelemetryExtension': {
        'cortex_generator_metadata': (3, 'CortexGeneratorMetadata'),
        # 6.2 会话状态快照（实抓 85 KB：feature flags + 模型配置，不含对话正文）。
        'snapshot': (2, 'Snapshot'),
        # 2026-12-01 agy CLI 1.5.20 实抓：请求上下文(11)、步骤上下文(12)、消息投递(38)。
        'request_context': (11, 'RequestContext'),
        'step_context': (12, 'StepContext'),
        'trajectory_context': (13, 'TrajectoryContext'),
        'error_event': (15, 'ErrorEvent'),
        'message_delivery': (38, 'MessageDelivery'),
        'ide_name': (16, 'str'), 'ide_version': (17, 'str'), 'os': (18, 'str'),
        'arch': (19, 'str'), 'is_redacted': (24, 'int'), 'product_name': (27, 'str'),
        # CLI 实抓新增：22 订阅层级、25 出口国家。
        'tier': (22, 'str'), 'country': (25, 'str')},
    # 6.2 会话状态快照。实抓里 85 KB 的主体是 IDE 的 feature flag 列表与模型
    # 配置；网关没有等价运行时状态，只发可验证的标识段，不编造开关表。
    'Snapshot': {
        'session_uuid': (2, 'str'), 'conversation_uuid': (3, 'str'),
        'request_uuid': (4, 'str'), 'version': (9, 'int')},
    # 6.11 请求上下文；11.6 安装信息，实抓里安装 UUID 在 11.6.3、会话在 11.6.6。
    'RequestContext': {
        'request_id': (1, 'str'), 'session_uuid': (2, 'str'), 'request_type': (3, 'int'),
        'capabilities': (4, 'int'), 'install': (6, 'InstallInfo'),
        'ide_version': (7, 'str'), 'ide_name': (8, 'str'), 'os': (9, 'str')},
    'InstallInfo': {
        'installation_uuid': (3, 'str'), 'session_uuid': (6, 'str'),
        'project_name': (18, 'str'), 'environment_type': (25, 'int')},
    # 6.12 步骤上下文。
    'StepContext': {
        'request_id': (3, 'str'), 'trajectory_id': (4, 'str'), 'step_index': (5, 'int'),
        'session_uuid': (8, 'str')},
    # 6.13 轨迹上下文。
    'TrajectoryContext': {
        'installation_uuid': (2, 'str'), 'phase': (4, 'int')},
    # 6.15 错误事件；实抓 15.1 是 {category, timestamp, source}。
    'ErrorEvent': {
        'category': (1, 'str'), 'timestamp': (2, 'int'), 'source': (3, 'str')},
    # 6.38 消息投递。
    'MessageDelivery': {
        'stage': (1, 'str'), 'channel': (2, 'str'), 'source': (3, 'str'), 'outcome': (4, 'str'),
        'request_id': (7, 'str'), 'trajectory_id': (8, 'str'), 'delivered': (9, 'int')},
    'CortexGeneratorMetadata': {'trajectory_id': (1, 'str'), 'cascade_id': (2, 'str'),
                               'generator_metadata': (3, 'CortexStepGeneratorMetadata'),
                               'plan_model': (12, 'str')},
    'CortexStepGeneratorMetadata': {'chat_model': (1, 'ChatModelMetadata'), 'step_indices': (2, 'packed')},
    'ChatModelMetadata': {'usage': (4, 'ModelUsageStats'), 'response_model': (19, 'str')},
    'ModelUsageStats': {'input_tokens': (2, 'int'), 'output_tokens': (3, 'int'),
                        'cache_read_tokens': (5, 'int'), 'thinking_output_tokens': (9, 'int'),
                        'response_output_tokens': (10, 'int'), 'response_id': (11, 'str')},
}


def _varint(value):
    if type(value) is not int or not 0 <= value < 2**64:
        raise ValueError('Invalid unsigned protobuf value')
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def encode_message(name, value):
    encoded = bytearray()
    for key, item in value.items():
        number, kind = MESSAGES[name][key]  # reject undeclared fields
        for entry in item if kind.endswith('[]') else [item]:
            item_kind = kind.removesuffix('[]')
            if item_kind == 'int':
                encoded += _varint(number << 3) + _varint(entry)
                continue
            raw = (entry.encode() if item_kind == 'str' else
                   b''.join(_varint(i) for i in entry) if item_kind == 'packed' else
                   encode_message(item_kind, entry))
            encoded += _varint((number << 3) | 2) + _varint(len(raw)) + raw
    return bytes(encoded)


def _uuid_like(value):
    """把 hex/裸 uuid 规范成 8-4-4-4-12 形态；不合法返回 None。"""
    if not isinstance(value, str):
        return None
    raw = value.strip().replace('-', '').lower()
    if len(raw) != 32 or any(c not in '0123456789abcdef' for c in raw):
        return None
    return f'{raw[0:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:32]}'


def _extension_base(snapshot, event):
    """所有事件共有的身份段：版本/平台/层级/国家 + 请求上下文 + 模型元数据。"""
    def text(key):
        value = event.get(key)
        return value if isinstance(value, str) and 0 < len(value) <= 256 else None

    extension = {'ide_name': 'antigravity', 'is_redacted': 1, 'product_name': 'cli'}
    for name, pattern in [('ide_version', r'antigravity/(?:hub|cli)/([^ ]+)'),
                          ('os', r'os_type=([^; )]+)'), ('arch', r'arch=([^; )]+)')]:
        match = re.search(pattern, snapshot.user_agent)
        if match:
            extension[name] = match.group(1)
    tier = text('tier')
    if tier:
        extension['tier'] = tier
    country = text('country')
    if country and len(country) <= 4:
        extension['country'] = country.upper()

    session_uuid = _uuid_like(text('cascade_id'))
    request_id = text('request_id') or text('label_request_id')
    installation = _uuid_like(getattr(snapshot, 'installation_id', None))
    # 实抓 6.11.1 是请求级 UUID；用本次生成的 event_id（同一请求的所有事件
    # 共享一个）填入，本地 requestId 的 agent/... 形态不写进 wire。
    context = {'request_type': 4, 'capabilities': 17}
    request_uuid = _uuid_like(event.get('event_id'))
    if request_uuid:
        context['request_id'] = request_uuid
    if session_uuid:
        context['session_uuid'] = session_uuid
    install = {'environment_type': 2, 'project_name': text('project') or 'default-cli-project'}
    if installation:
        install['installation_uuid'] = installation
    if session_uuid:
        install['session_uuid'] = session_uuid
    context['install'] = install
    if extension.get('ide_version'):
        context['ide_version'] = extension['ide_version']
    context['ide_name'] = 'antigravity'
    if extension.get('os'):
        context['os'] = extension['os']
    extension['request_context'] = context

    generator = {}
    if text('trajectory_id'):
        generator['trajectory_id'] = text('trajectory_id')
    if text('cascade_id'):
        generator['cascade_id'] = text('cascade_id')
    if text('model_id'):
        generator['plan_model'] = text('model_id')
    if generator:
        extension['cortex_generator_metadata'] = generator
    return extension


def hub_generation_event(snapshot, event):
    """单条步骤响应事件（event_type=11），保留给既有调用方。"""
    events = hub_generation_events(snapshot, event)
    return events[0] if events else {'source_extension': {}}


def hub_generation_events(snapshot, event):
    """一次生成对应的全部事件，对齐 agy CLI 1.5.20 实抓的事件类型。

    实抓一次会话 21 条、8 种（1 快照 / 2 模型 / 5 心跳 / 10 请求 / 11 步骤 /
    12 轨迹 / 14 错误 / 37 投递）。这里按网关真实拥有的事实逐类发：

        10 请求元数据  base 里的 request_context
        12 轨迹        trajectory_context（安装 UUID + 阶段）
        2  模型元数据  plan_model + step 索引
        11 步骤响应     step_context + usage + response_model
        37 消息投递     message_delivery
        14 错误事件     仅本次请求失败时（5xx/网络错误）

    不发的两类都有明确理由，见 reports/agy-cli-1.5.20-telemetry-2026-12-01.md §8：
    1 会话快照需整段对话正文（等于替用户上报 prompt），5 心跳在网关侧没有
    真实发生源。
    """
    base = _extension_base(snapshot, event)

    def clone(extra):
        merged = deepcopy(base)
        for key, value in extra.items():
            merged[key] = deepcopy(value)
        return {'source_extension': merged}

    session_uuid = _uuid_like(event.get('cascade_id'))
    installation = _uuid_like(getattr(snapshot, 'installation_id', None))
    index = event.get('last_step_index')
    step_index = int(index) if isinstance(index, str) and index.isdecimal() and int(index) < 2**32 else None

    events = []

    # 10 请求元数据：只带请求上下文
    events.append({**clone({}), 'event_type': 10})

    # 12 轨迹上下文
    trajectory = {'phase': 3}
    if installation:
        trajectory['installation_uuid'] = installation
    events.append({**clone({'trajectory_context': trajectory}), 'event_type': 12})

    # 2 模型元数据
    model_meta = {'cortex_generator_metadata': dict(deepcopy(base.get('cortex_generator_metadata', {})))}
    if step_index is not None:
        model_meta['cortex_generator_metadata']['generator_metadata'] = {
            'chat_model': {}, 'step_indices': [step_index]}
    events.append({**clone(model_meta), 'event_type': 2})

    # 11 步骤响应：usage + 响应模型 + 步骤上下文
    usage = {}
    for local, wire in [('promptTokenCount', 'input_tokens'), ('cachedContentTokenCount', 'cache_read_tokens'),
                        ('thoughtsTokenCount', 'thinking_output_tokens'), ('candidatesTokenCount', 'response_output_tokens')]:
        value = event.get(local)
        if type(value) is int and 0 <= value < 2**53:
            usage[wire] = value
    if type(event.get('candidatesTokenCount')) is int:
        usage['output_tokens'] = event.get('candidatesTokenCount', 0) + (event.get('thoughtsTokenCount') or 0)
    if isinstance(event.get('response_id'), str) and event['response_id']:
        usage['response_id'] = event['response_id']

    step = {}
    step_request = _uuid_like(event.get('request_id') or event.get('label_request_id'))
    if step_request:
        step['request_id'] = step_request
    trajectory_uuid = _uuid_like(event.get('trajectory_id'))
    if trajectory_uuid:
        step['trajectory_id'] = trajectory_uuid
    if session_uuid:
        step['session_uuid'] = session_uuid
    if step_index is not None:
        step['step_index'] = step_index

    step_event = {'cortex_generator_metadata': dict(deepcopy(base.get('cortex_generator_metadata', {})))}
    chat = {'usage': usage} if usage else {}
    if isinstance(event.get('response_model'), str) and event['response_model']:
        chat['response_model'] = event['response_model']
    if chat:
        step_event['cortex_generator_metadata']['generator_metadata'] = {
            'chat_model': chat, 'step_indices': [step_index] if step_index is not None else []}
    if step:
        step_event['step_context'] = step
    events.append({**clone(step_event), 'event_type': 11})

    # 37 消息投递
    status = event.get('http_status')
    delivery = {'stage': 'pre_invocation', 'channel': 'message_delivery', 'source': 'builtin',
                'outcome': 'success' if status in (200, None) else 'error', 'delivered': 1}
    if step_request:
        delivery['request_id'] = step_request
    if trajectory_uuid:
        delivery['trajectory_id'] = trajectory_uuid
    events.append({**clone({'message_delivery': delivery}), 'event_type': 37})

    # 1 会话快照：只在调用方标记时发（每会话一次；内容为标识段）。
    if event.get('snapshot'):
        snapshot = {'version': 1}
        if session_uuid:
            snapshot['session_uuid'] = session_uuid
        if session_uuid:
            snapshot['conversation_uuid'] = session_uuid
        request_uuid = _uuid_like(event.get('event_id'))
        if request_uuid:
            snapshot['request_uuid'] = request_uuid
        events.append({**clone({'snapshot': snapshot}), 'event_type': 1})

    # 5 心跳：由调用方按随机概率附带，形态为空 extension。
    if event.get('heartbeat'):
        events.append({**clone({}), 'event_type': 5})

    # 14 错误事件：只有真实失败才发
    if status is not None and status >= 400:
        error_event = {'category': 'LS_ERROR', 'timestamp': int(time.time() * 1000),
                       'source': 'cloudcode-pa.googleapis.com'}
        events.append({**clone({'error_event': error_event}), 'event_type': 14})
    return events
