"""Real panel templates: TUI/ACP surface and ACP client config load/save."""

from html import unescape
import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest


FRONT = Path(__file__).resolve().parents[1] / "front"
REPLAY = """
window.onload = () => {};
document.addEventListener('DOMContentLoaded', async () => {
try {
    const surface = document.getElementById('antigravityCliSurface');
    const command = document.getElementById('antigravityAcpCommand');
    const timeout = document.getElementById('antigravityAcpTimeoutSeconds');
    const fsRead = document.getElementById('antigravityAcpClientFsRead');
    const defaults = {enabled: false, requests_per_minute: 0, requests_per_hour: 0,
                      generated_tokens_per_minute: 0, generated_tokens_per_hour: 0};
    let values = {
        antigravity_cli_surface: 'acp',
        antigravity_acp_command: 'agy',
        antigravity_acp_subcommand: 'acp',
        antigravity_acp_auth_method: 'oauth-personal',
        antigravity_acp_timeout_seconds: 300,
        antigravity_acp_client_fs_read: false,
        antigravity_acp_client_name: 'gcli2api',
        antigravity_acp_client_version: '1.0'
    };
    const writes = [];
    window.setTimeout = () => 0;
    window.fetch = async (url, options) => {
        if (options?.method === 'POST') {
            const saved = JSON.parse(options.body).config;
            saved.text_account_retry_status_codes = saved.text_account_retry_status_codes
                .split(',').map(value => Number(value.trim()));
            writes.push(saved);
            values = {...values, ...saved};
            return new Response(JSON.stringify({saved_config: saved}));
        }
        return new Response(JSON.stringify({config: values, env_locked: [],
            account_usage_defaults: defaults, capture_schema: {}}));
    };
    await loadConfig();
    const snapshot = {
        loaded: [surface.value, command.value, timeout.value, fsRead.checked]
    };
    surface.value = 'tui';
    command.value = '/usr/bin/agy';
    timeout.value = '600';
    fsRead.checked = true;
    await saveConfig();
    const wrote = writes[0] || {};
    snapshot.wrote = [
        wrote.antigravity_cli_surface,
        wrote.antigravity_acp_command,
        wrote.antigravity_acp_timeout_seconds,
        wrote.antigravity_acp_client_fs_read
    ];
    document.getElementById('loginSection').style.display = 'none';
    document.getElementById('mainSection').classList.remove('hidden');
    document.querySelectorAll('.tab-content').forEach(tab => {
        tab.classList.remove('active'); tab.style.display = 'none';
    });
    const tab = surface.closest('.tab-content');
    tab.classList.add('active'); tab.style.removeProperty('display');
    switchConfigTab('models');
    window.revealCompatibilityField?.(surface);
    surface.scrollIntoView({block: 'center', behavior: 'instant'});
    snapshot.visible = [surface, command, timeout, fsRead].every(field => field.getBoundingClientRect().height > 0);
    snapshot.controlsFit = [surface, command, timeout, fsRead].every(field => {
        const rect = field.getBoundingClientRect();
        return rect.left >= 0 && rect.right <= innerWidth;
    });
    snapshot.viewport = innerWidth;
    document.getElementById('test-result').textContent = JSON.stringify(snapshot);
} catch (error) {
    document.getElementById('test-result').textContent = String(error.stack);
}
});
"""


@pytest.mark.parametrize("template,width", [
    ("control_panel.html", 1440), ("control_panel.html", 1024),
    ("control_panel_mobile.html", 768), ("control_panel_mobile.html", 320),
])
def test_cli_surface_controls_round_trip(template, width, tmp_path):
    chrome = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chrome")
    if not chrome:
        pytest.skip("Chrome required for panel DOM regression")
    page = tmp_path / template
    source = FRONT.joinpath(template).read_text(encoding="utf-8")
    source = source.replace("<head>", f'<head><base href="{FRONT.parent.as_uri()}/">')
    page.write_text(source.replace(
        "</body>", '<output id="test-result" hidden></output><script>' + REPLAY + '</script></body>'
    ), encoding="utf-8")
    result = subprocess.run([
        chrome, "--headless", "--no-sandbox", "--disable-background-networking", "--disable-extensions",
        "--host-resolver-rules=MAP * ~NOTFOUND", f"--window-size={width},1000",
        "--user-data-dir=" + str(tmp_path / "profile"), "--virtual-time-budget=1000",
        "--screenshot=" + str(tmp_path / "cli-surface.png"), "--dump-dom", page.as_uri(),
    ], capture_output=True, encoding="utf-8", errors="replace", check=True, timeout=30)
    output = re.search(r'<output id="test-result"[^>]*>(.*?)</output>', result.stdout, re.S)
    assert output and output[1].startswith("{"), output and unescape(output[1])
    data = json.loads(unescape(output[1]))
    assert data["loaded"] == ["acp", "agy", "300", False]
    assert data["wrote"] == ["tui", "/usr/bin/agy", 600, True]
    assert data["visible"] and data["controlsFit"], data
