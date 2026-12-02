"""Exercise the warmup dashboard in the real desktop and mobile templates."""
import json
from html import unescape
from pathlib import Path
import re
import shutil
import subprocess

import pytest


FRONT = Path(__file__).resolve().parents[1] / "front"
REPLAY = """
window.onload = () => {};
(async () => {
    const config = {
        account_initial_concurrency: 1, account_target_concurrency: 0,
        account_initial_interval_ms: 1500, account_target_interval_ms: 80,
        observation_days: 10, max_level: 3,
    };
    const state = (filename, status, extra = {}) => ({
        credential_name: filename, user_email: filename.replace('.json', '@example.com'),
        status, config, level: 0, success_count: 4,
        schedule: {progress: .5, elapsed_seconds: 5 * 86400},
        limits: {account_concurrency: 1, account_interval: 1.5},
        target_limits: {account_concurrency: 15, account_interval: .08}, ...extra,
    });
    const data = {defaults: config, ip_groups: {}, accounts: {
        'first.json': state('first.json', 'warming'),
        'target.json': state('target.json', 'active', {
            level: 3, limits: {account_concurrency: 15, account_interval: .08},
        }),
        'paused.json': state('paused.json', 'paused'),
        'forbidden.json': state('forbidden.json', 'account_forbidden'),
        'complete.json': state('complete.json', 'active'),
        'cancelled.json': state('cancelled.json', 'cancelled'),
        'off.json': state('off.json', 'off'),
    }, ban_age: {known: 6, missing: 2, missing_warmed: 1, buckets: [
        {label: '0–6 小时', count: 1, warmed: 0, never: 1},
        {label: '6–24 小时', count: 2, warmed: 1, never: 1},
        {label: '1–3 天', count: 0, warmed: 0, never: 0},
        {label: '3–7 天', count: 1, warmed: 0, never: 1},
        {label: '7–14 天', count: 2, warmed: 2, never: 0},
        {label: '14–30 天', count: 1, warmed: 0, never: 1},
        {label: '30 天以上', count: 1, warmed: 0, never: 1},
    ], groups: {
        warmed: {known: 3, median_seconds: 9 * 86400},
        never: {known: 3, median_seconds: 2 * 86400},
    }}};
    // The credential page contains only an unrelated account: dashboard totals
    // and names must still come from the full overview, not the current page.
    AppState.antigravityCreds.data = {'off.json': {filename: 'off.json'}};
    window.fetch = async () => new Response(JSON.stringify(data));
    await loadAntigravityWarmupOverview();
    const root = document.querySelector('.warmup-dashboard');
    const chips = [...document.querySelectorAll('#antigravityWarmupSummary [data-warmup-filter]')];
    const snapshot = {
        summary: document.getElementById('antigravityWarmupSummary').textContent,
        chipCount: chips.length,
        activeChip: document.querySelector('#antigravityWarmupSummary .warmup-chip.is-active')?.dataset.warmupFilter,
        rows: [...root.querySelectorAll('tbody tr')].map(row => row.textContent),
        settingsClosed: !document.getElementById('antigravityWarmupSettings').open,
        visibleWithoutExpanding: root.querySelector('.warmup-table').closest('details') === null,
        completionButtons: root.querySelectorAll('[data-warmup-complete]').length,
        // 「养号后多久封号」留在养号看板里，排在账号表之前，7 / 14 / 30 天各占一条，
        // 同一张图用两种颜色区分养过号与没养号。
        banAgeHidden: document.getElementById('antigravityWarmupBanAge').hidden,
        banAgeFirst: Boolean(
            document.getElementById('antigravityWarmupBanAge')
                .compareDocumentPosition(document.getElementById('antigravityWarmupAccounts'))
            & Node.DOCUMENT_POSITION_FOLLOWING
        ),
        banAgeLegend: [...document.querySelectorAll('.warmup-banage-legend span')]
            .map(el => el.textContent.trim()),
        banAgeRows: [...document.querySelectorAll('#antigravityWarmupBanAgeBars .warmup-banage-row')]
            .map(row => ({
                label: row.querySelector('.warmup-banage-label').textContent,
                warmed: row.querySelector('b.is-warmed').textContent,
                never: row.querySelector('b.is-never').textContent,
                warmedWidth: row.querySelector('i.is-warmed')?.style.width ?? null,
                neverWidth: row.querySelector('i.is-never')?.style.width ?? null,
            })),
        banAgeNote: document.getElementById('antigravityWarmupBanAgeNote').textContent,
        banAgeMeta: document.getElementById('antigravityWarmupBanAgeMeta').textContent,
        banAgeStats: [...document.querySelectorAll('#antigravityWarmupBanAgeStats .warmup-banage-stat')]
            .map(el => el.textContent.replace(/\\s+/g, ' ').trim()),
    };
    // 汇总行即筛选项：点「已完成」应只显示 active 的两行。
    document.querySelector('#antigravityWarmupSummary [data-warmup-filter="active"]').click();
    snapshot.activeRows = [...root.querySelectorAll('tbody tr')].map(row => row.textContent);
    document.querySelector('#antigravityWarmupSummary [data-warmup-filter="all"]').click();
    snapshot.allRows = [...root.querySelectorAll('tbody tr')].length;
    document.querySelector('#antigravityWarmupSummary [data-warmup-filter="paused"]').click();
    snapshot.pausedRows = [...root.querySelectorAll('tbody tr')].map(row => row.textContent);
    document.querySelector('#antigravityWarmupSummary [data-warmup-filter="account_forbidden"]').click();
    snapshot.exitRows = [...root.querySelectorAll('tbody tr')].map(row => row.textContent);
    document.querySelector('#antigravityWarmupSummary [data-warmup-filter="warming"]').click();
    snapshot.backToWarming = [...root.querySelectorAll('tbody tr')].length;

    root.querySelector('[data-warmup-manage]').click();
    snapshot.dialog = document.querySelector('dialog[open]').textContent;
    snapshot.fields = [...document.querySelectorAll('dialog[open] [data-warmup-key]')].map(input => input.dataset.warmupKey);
    const fields = document.querySelector('#warmupAccountFields');
    const initialInterval = fields.querySelector('[data-warmup-key="account_initial_interval_ms"]');
    const targetInterval = fields.querySelector('[data-warmup-key="account_target_interval_ms"]');
    snapshot.intervalSeconds = [initialInterval.value, targetInterval.value];
    snapshot.intervalRoundtrip = readAntigravityWarmupConfigFields(fields);
    initialInterval.value = '30';
    targetInterval.value = '2';
    snapshot.secondsValid = initialInterval.checkValidity() && targetInterval.checkValidity();
    snapshot.secondsPayload = readAntigravityWarmupConfigFields(fields);
    targetInterval.value = '0.125';
    snapshot.fractionPayload = readAntigravityWarmupConfigFields(fields);
    snapshot.defaultsPayload = readAntigravityWarmupConfigFields(document.getElementById('antigravityWarmupDefaultsForm'));
    document.querySelector('dialog[open]').close();
    document.querySelector('[data-warmup-key="observation_days"]').value = '42';
    await loadAntigravityWarmupOverview();
    snapshot.draftKept = document.querySelector('[data-warmup-key="observation_days"]').value;
    window.fetch = async () => new Response('{}', {status: 503});
    await loadAntigravityWarmupOverview(false);
    snapshot.error = document.getElementById('antigravityWarmupError').textContent;
    snapshot.rowsAfterError = root.querySelectorAll('tbody tr').length;
    window.fetch = async () => new Response(JSON.stringify({defaults: config, accounts: {}, ip_groups: {}}));
    await loadAntigravityWarmupOverview();
    snapshot.empty = root.querySelector('.warmup-empty').textContent;
    snapshot.emptySummary = document.getElementById('antigravityWarmupSummary').textContent;
    snapshot.errorCleared = document.getElementById('antigravityWarmupError').hidden;
    // Restore representative data for visual inspection at both sizes.
    window.fetch = async () => new Response(JSON.stringify(data));
    await loadAntigravityWarmupOverview();
    document.getElementById('loginSection').style.display = 'none';
    document.getElementById('mainSection').classList.remove('hidden');
    document.querySelectorAll('.tab-content').forEach(el => {
        el.classList.remove('active');
        el.style.display = 'none';
    });
    const tab = root.closest('.tab-content');
    tab.classList.add('active');
    tab.style.display = 'block';
    await document.fonts.ready;
    root.scrollIntoView({block: 'start', behavior: 'instant'});
    snapshot.width = root.getBoundingClientRect().width;
    snapshot.overflow = root.scrollWidth > root.clientWidth;
    document.getElementById('test-result').textContent = JSON.stringify(snapshot);
})().catch(error => document.getElementById('test-result').textContent = String(error.stack));
"""


@pytest.mark.parametrize(("template", "size"), [
    ("control_panel.html", "1440,1000"),
    ("control_panel_mobile.html", "390,1000"),
])
def test_warmup_dashboard(template, size, tmp_path):
    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        pytest.skip("Chrome required for panel DOM regression")
    (tmp_path / "front").symlink_to(FRONT, target_is_directory=True)
    page = tmp_path / template
    page.write_text(FRONT.joinpath(template).read_text().replace(
        "</body>", '<output id="test-result" hidden></output><script>' + REPLAY + '</script></body>'
    ))
    result = subprocess.run([
        chrome, "--headless", "--no-sandbox", "--disable-background-networking", "--disable-extensions",
        "--host-resolver-rules=MAP * ~NOTFOUND", "--window-size=" + size,
        "--user-data-dir=" + str(tmp_path / "profile"), "--virtual-time-budget=1000",
        "--screenshot=" + str(tmp_path / "dashboard.png"), "--dump-dom", page.as_uri(),
    ], capture_output=True, text=True, check=True, timeout=30)
    output = re.search(r'<output id="test-result"[^>]*>(.*?)</output>', result.stdout, re.S)
    assert output and output[1].startswith("{"), output and output[1]
    data = json.loads(unescape(output[1]))
    assert data["chipCount"] == 5
    assert data["activeChip"] == "warming"
    assert "养号中 1 个" in data["summary"] and "已完成 2 个" in data["summary"]
    # 默认选中「养号中」，只列出 warming 的行（与汇总数字一致）。
    assert len(data["rows"]) == 1 and "养号中" in data["rows"][0]
    # 点「已完成」→ active 两行；点「全部」→ 5 个；再点回「养号中」→ 1 个。
    assert len(data["activeRows"]) == 2 and all("已完成" in row for row in data["activeRows"])
    assert data["allRows"] == 5
    assert data["backToWarming"] == 1
    assert "first@example.com" in data["rows"][0]
    assert "并发 15" in data["rows"][0] and "间隔 0.08 秒" in data["rows"][0]
    # 养号已改为「驻留时长 × 本档成功」双门控：进度文案显示本档成功下限与驻留要求，
    # 不再是旧的「x / 10 次 + 观察 N / 30 分钟」窗口指标。
    assert "50.0%" in data["rows"][0]
    assert "120 小时" in data["rows"][0]
    assert "观察天数" in data["dialog"] and "IP 组" not in data["dialog"]
    assert all("target@example.com" not in row for row in data["rows"])
    # 暂停 / 已退出两类默认不在「养号中」视图里，通过筛选查看。
    assert all("养号已暂停" not in row for row in data["rows"])
    assert "养号已暂停" in data["pausedRows"][0] and "已永久退出养号" in data["exitRows"][0]
    assert data["completionButtons"] == 0
    # 分桶顺序固定，7 / 14 / 30 天边界都单独成行。
    assert data["banAgeHidden"] is False
    assert data["banAgeFirst"] is True, "分布图应在账号表之前"
    assert data["banAgeLegend"] == ["养过号", "没养号"]
    assert [row["label"] for row in data["banAgeRows"]] == [
        "0–6 小时", "6–24 小时", "1–3 天", "3–7 天", "7–14 天", "14–30 天", "30 天以上",
    ]
    # 同一档位两条彩色轨：7–14 天只有养过号 2 个，1–3 天两组都空。
    assert data["banAgeRows"][4]["warmed"] == "2" and data["banAgeRows"][4]["never"] == "0"
    assert data["banAgeRows"][4]["warmedWidth"] == "100%"
    assert data["banAgeRows"][4]["neverWidth"] is None
    # 6–24 小时 1 蓝 + 1 灰，各占 50%，两段相接组成一根满长柱子。
    assert data["banAgeRows"][1]["warmedWidth"] == "50%"
    assert data["banAgeRows"][1]["neverWidth"] == "50%"
    assert data["banAgeRows"][2]["warmed"] == "0" and data["banAgeRows"][2]["never"] == "0"
    assert data["banAgeRows"][2]["warmedWidth"] is None, "空档不画柱"
    assert data["banAgeRows"][6]["never"] == "1"
    # 一个档位一根柱，柱内按数量切段（max = 各档总数最大值 2）：
    # 0–6 小时 只有 1 个没养号 => 50%；7–14 天 2 个养过号 => 100% 纯蓝。
    assert data["banAgeRows"][0]["warmed"] == "0" and data["banAgeRows"][0]["never"] == "1"
    assert data["banAgeRows"][0]["warmedWidth"] is None
    assert data["banAgeRows"][0]["neverWidth"] == "50%"
    # 结论前置：两张中位卡先给结论，注脚只讲口径与数据缺口。
    assert data["banAgeMeta"] == "样本 6 · 缺首次 403 2"
    assert len(data["banAgeStats"]) == 2
    assert data["banAgeStats"][0].startswith("养过号 9天")
    assert "中位 · 3 个被封" in data["banAgeStats"][0]
    assert data["banAgeStats"][1].startswith("没养号 2天")
    note = data["banAgeNote"]
    assert "口径：账号导入时间 → 首次 403 时刻" in note
    assert "另有 2 个 403 历史账号缺「首次 403」时刻未计入" in note
    assert "其中养过号 1 个" in note
    assert "两组不是随机对照" in note
    assert data["settingsClosed"] and data["visibleWithoutExpanding"]
    assert "first.json" in data["dialog"] and "当前状态：养号中" in data["dialog"]
    assert data["fields"] == ["account_initial_concurrency", "account_target_concurrency",
                              "account_initial_interval_ms", "account_target_interval_ms", "observation_days"]
    assert "账号初始发起间隔（秒）" in data["dialog"]
    assert "账号目标发起间隔（秒）" in data["dialog"]
    assert data["intervalSeconds"] == ["1.5", "0.08"]
    for payload in (data["intervalRoundtrip"], data["defaultsPayload"]):
        assert payload["account_initial_interval_ms"] == 1500
        assert payload["account_target_interval_ms"] == 80
    assert data["secondsValid"]
    assert data["secondsPayload"]["account_initial_interval_ms"] == 30000
    assert data["secondsPayload"]["account_target_interval_ms"] == 2000
    assert data["fractionPayload"]["account_target_interval_ms"] == 125
    assert data["draftKept"] == "42"
    assert "保留上次结果" in data["error"] and data["rowsAfterError"] == 1
    assert data["empty"] == "暂无正在养号的账号。" and "养号中 0 个" in data["emptySummary"]
    assert data["errorCleared"] and data["width"] > 300 and not data["overflow"]
