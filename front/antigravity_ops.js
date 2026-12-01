/* 账号管理 · 运维视图：IP 池 / 隔离池
 * 数据来自 GET ./antigravity/ip-pool、./antigravity/quarantine。
 * 只读渲染：动作按钮复用既有账号动作，不在这里发明新的写入接口。 */

window.AgyOps = window.AgyOps || { ipPool: null, quarantine: null, poolSelection: new Set() };

function agyOpsEsc(value) {
    return String(value == null ? '' : value)
        .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function agyOpsTime(epochSeconds) {
    if (!epochSeconds) return '—';
    const d = new Date(Number(epochSeconds) * 1000);
    const p = (n) => String(n).padStart(2, '0');
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function agyOpsDuration(seconds) {
    const s = Math.max(0, Math.floor(Number(seconds) || 0));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (d) return `${d} 天 ${h} 小时`;
    if (h) return `${h} 小时 ${m} 分`;
    return `${m} 分`;
}

function agyOpsTokens(value) {
    const n = Number(value) || 0;
    if (n >= 1e8) return `${(n / 1e8).toFixed(2)} 亿`;
    if (n >= 1e4) return `${(n / 1e4).toFixed(1)} 万`;
    return String(n);
}

const AGY_OPS_STATE_LABEL = {
    bound: ['已绑定', 'g'],
    free: ['空闲', 'n'],
    expired: ['已过期', 'r'],
    cooling: ['冷却中', 'y'],
    reserved: ['保留期', 'y'],
};

/* ---------------- IP 池 ---------------- */

async function loadIpPool(showErrors = true) {
    const errorBox = document.getElementById('ipPoolError');
    try {
        const response = await fetch('./antigravity/ip-pool', { headers: getAuthHeaders() });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '加载 IP 池失败');
        AgyOps.ipPool = data;
        if (errorBox) errorBox.hidden = true;
        renderIpPool();
    } catch (err) {
        if (errorBox) { errorBox.textContent = String(err.message || err); errorBox.hidden = false; }
        if (showErrors && typeof showToast === 'function') showToast(String(err.message || err), 'error');
    }
}

function renderIpPool() {
    const data = AgyOps.ipPool;
    if (!data) return;
    const counts = data.counts || {};
    const total = data.total || 0;
    const tiles = document.getElementById('ipPoolTiles');
    if (tiles) {
        tiles.innerHTML = [
            ['节点总数', total, ''],
            ['可用未绑定', counts.free || 0, 'ok'],
            ['已绑定', counts.bound || 0, 'blue'],
            ['已过期', counts.expired || 0, 'warn'],
            ['冷却中', counts.cooling || 0, ''],
            ['保留期', counts.reserved || 0, ''],
        ].map(([k, v, cls]) => `<div class="ops-tile ${cls}"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');
    }
    const subtitle = document.getElementById('ipPoolSubtitle');
    if (subtitle) {
        const nodes = data.nodes || [];
        const perGroup = {};
        nodes.forEach((n) => { perGroup[n.group_id] = (perGroup[n.group_id] || 0) + 1; });
        const groupList = Array.isArray(data.groups)
            ? data.groups : Object.values(data.groups || {});
        const groups = groupList
            .map((g) => `${g.name}(${perGroup[g.id] || 0})`)
            .join('、') || '—';
        subtitle.textContent = `分组 ${groups} · 一号一出口（独占绑定）· 共 ${total} 个节点`;
    }
    renderIpPoolTable();
}

function renderIpPoolTable() {
    const data = AgyOps.ipPool;
    const host = document.getElementById('ipPoolTable');
    if (!data || !host) return;
    const term = (document.getElementById('ipPoolSearch')?.value || '').trim().toLowerCase();
    const stateFilter = document.getElementById('ipPoolStateFilter')?.value || '';
    const rows = (data.nodes || []).filter((n) => {
        if (stateFilter && n.state !== stateFilter) return false;
        if (!term) return true;
        return [n.egress_ip, n.name, n.email, n.credential].join(' ').toLowerCase().includes(term);
    });
    const counter = document.getElementById('ipPoolCount');
    if (counter) counter.textContent = `显示 ${rows.length} / ${(data.nodes || []).length} 个节点`;

    if (!rows.length) {
        host.innerHTML = '<div class="ops-empty">没有匹配的节点</div>';
        return;
    }
    const picked = AgyOps.poolSelection || new Set();
    const reservedRows = rows.filter((n) => n.state === 'reserved' && n.egress_ip);
    const allPicked = reservedRows.length > 0 && reservedRows.every((n) => picked.has(n.egress_ip));
    const body = rows.map((n) => {
        const [label, cls] = AGY_OPS_STATE_LABEL[n.state] || ['—', 'n'];
        const pick = n.state === 'reserved' && n.egress_ip
            ? `<input type="checkbox" class="ip-pool-pick" data-ip="${agyOpsEsc(n.egress_ip)}"`
              + `${picked.has(n.egress_ip) ? ' checked' : ''} onchange="toggleIpPoolRow(this)">`
            : '';
        const expiry = n.expires_at ? agyOpsTime(n.expires_at) : '—';
        const expiryCell = n.state === 'expired'
            ? `<span style="color:#c5221f">${agyOpsTime(n.expires_at)}</span>` : expiry;
        const reservation = n.reservation
            ? `<div class="file">保留至 ${agyOpsTime(n.reservation.expires_at)}</div>` : '';
        const node = n.egress_ip || '(未解析)';
        return `<tr>
            <td>${pick}</td>
            <td>${agyOpsEsc(n.name || '#' + n.id)}</td>
            <td class="mono">${agyOpsEsc(node)}</td>
            <td><span class="ops-pill ${cls}">${label}</span>${reservation}</td>
            <td>${n.email ? `<div class="mail">${agyOpsEsc(n.email)}</div>` : ''}${n.credential ? `<div class="file">${agyOpsEsc(n.credential)}</div>` : '<span style="color:#bdc1c6">—</span>'}</td>
            <td>${n.failure_count || 0}</td>
            <td>${expiryCell}</td>
        </tr>`;
    }).join('');
    host.innerHTML = `<table class="ops-table"><thead><tr>
        <th style="width:28px"><input type="checkbox"${allPicked ? ' checked' : ''} onchange="toggleIpPoolSelectAll(this.checked)"></th>
        <th>节点</th><th>出口 IP</th><th>状态</th><th>绑定账号</th><th>失败次数</th><th>到期</th>
    </tr></thead><tbody>${body}</tbody></table>`;
    updateIpPoolReleaseLabel();
    void host;
}

/* ---------------- 保留期批量释放 ---------------- */

function ipPoolVisibleRows() {
    const data = AgyOps.ipPool;
    if (!data) return [];
    const term = (document.getElementById('ipPoolSearch')?.value || '').trim().toLowerCase();
    const stateFilter = document.getElementById('ipPoolStateFilter')?.value || '';
    return (data.nodes || []).filter((n) => {
        if (stateFilter && n.state !== stateFilter) return false;
        if (!term) return true;
        return [n.egress_ip, n.name, n.email, n.credential].join(' ').toLowerCase().includes(term);
    });
}

function toggleIpPoolRow(input) {
    const ip = input?.dataset?.ip;
    if (!ip) return;
    const picked = AgyOps.poolSelection;
    if (input.checked) picked.add(ip); else picked.delete(ip);
    updateIpPoolReleaseLabel();
}

function toggleIpPoolSelectAll(checked) {
    const picked = AgyOps.poolSelection;
    ipPoolVisibleRows()
        .filter((n) => n.state === 'reserved' && n.egress_ip)
        .forEach((n) => { if (checked) picked.add(n.egress_ip); else picked.delete(n.egress_ip); });
    renderIpPoolTable();
}

function updateIpPoolReleaseLabel() {
    const button = document.getElementById('ipPoolReleaseBtn');
    if (!button) return;
    const count = AgyOps.poolSelection ? AgyOps.poolSelection.size : 0;
    button.textContent = count ? `释放勾选的保留期（${count}）` : '释放勾选的保留期';
    button.disabled = count === 0;
}

async function releaseSelectedIpPool() {
    const picked = AgyOps.poolSelection;
    const ips = picked ? Array.from(picked) : [];
    if (!ips.length) {
        if (typeof showToast === 'function') showToast('先勾选要释放的保留期', 'error');
        return;
    }
    const ok = window.confirm(
        `确认释放 ${ips.length} 个出口的保留期？\n释放后这些 IP 会立刻参与新号导入分配，保留期记录保留。`,
    );
    if (!ok) return;
    const button = document.getElementById('ipPoolReleaseBtn');
    if (button) button.disabled = true;
    try {
        const response = await fetch('./antigravity/ip-pool/release-reservations', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({ egress_ips: ips }),
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '释放失败');
        picked.clear();
        if (typeof showToast === 'function') showToast(`已释放 ${data.released} 个出口的保留期`, 'success');
        await loadIpPool(false);
    } catch (err) {
        if (typeof showToast === 'function') showToast(String(err.message || err), 'error');
        if (button) button.disabled = false;
    }
}

/* ---------------- 隔离池 ---------------- */

async function loadQuarantine(showErrors = true) {
    const errorBox = document.getElementById('quarantineError');
    try {
        const response = await fetch('./antigravity/quarantine', { headers: getAuthHeaders() });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '加载隔离池失败');
        AgyOps.quarantine = data;
        if (errorBox) errorBox.hidden = true;
        renderQuarantine();
    } catch (err) {
        if (errorBox) { errorBox.textContent = String(err.message || err); errorBox.hidden = false; }
        if (showErrors && typeof showToast === 'function') showToast(String(err.message || err), 'error');
    }
}

const AGY_OPS_CATEGORY_LABEL = {
    account_forbidden: ['TOS_VIOLATION', 'r'],
    validation_required: ['VALIDATION_REQUIRED', 'y'],
    auth_invalid: ['凭证失效', 'y'],
    geo_blocked: ['地区拒绝', 'n'],
};

function heldOf(item, now) {
    return Boolean(item.reservation && item.reservation.expires_at > now);
}

function renderQuarantine() {
    const data = AgyOps.quarantine;
    if (!data) return;
    const items = data.items || [];
    const now = Date.now() / 1000;
    const held = items.filter((i) => i.reservation && i.reservation.expires_at > now).length;
    const released = items.filter((i) => i.binding_released && !heldOf(i, now)).length;
    const tiles = document.getElementById('quarantineTiles');
    if (tiles) {
        tiles.innerHTML = [
            ['隔离中', items.length, 'warn'],
            ['出口已释放', released, 'ok'],
            ['保留期内', held, ''],
            ['类别种类', Object.keys(data.by_category || {}).length, ''],
        ].map(([k, v, cls]) => `<div class="ops-tile ${cls}"><div class="k">${k}</div><div class="v">${v}</div></div>`).join('');
    }
    const subtitle = document.getElementById('quarantineSubtitle');
    if (subtitle) {
        subtitle.textContent = '被 403 移出轮转的账号不参与轮转、不持有出口 IP；复检拿到 200 才会重新分配 IP 并回到 L0 养号';
    }
    renderQuarantineTable();
}

function renderQuarantineTable() {
    const data = AgyOps.quarantine;
    const host = document.getElementById('quarantineTable');
    if (!data || !host) return;
    const term = (document.getElementById('quarantineSearch')?.value || '').trim().toLowerCase();
    const catFilter = document.getElementById('quarantineCategoryFilter')?.value || '';
    const now = Date.now() / 1000;
    const rows = (data.items || []).filter((i) => {
        if (catFilter && (i.category || 'unknown_403') !== catFilter) return false;
        if (!term) return true;
        return [i.email, i.credential, i.egress_ip].join(' ').toLowerCase().includes(term);
    });
    const counter = document.getElementById('quarantineCount');
    if (counter) counter.textContent = `显示 ${rows.length} / ${(data.items || []).length} 个账号`;
    if (!rows.length) {
        host.innerHTML = '<div class="ops-empty">隔离池为空</div>';
        return;
    }
    const body = rows.map((i) => {
        const key = i.category || 'unknown_403';
        const [label, cls] = AGY_OPS_CATEGORY_LABEL[key] || [key, 'n'];
        const r = i.reservation;
        let ipState = '<span class="ops-pill n">无记录</span>';
        if (r && r.expires_at > now) {
            ipState = `<span class="ops-pill y">保留至 ${agyOpsTime(r.expires_at)}</span>`;
        } else if (i.binding_released) {
            ipState = '<span class="ops-pill n">已释放</span>';
        }
        const stoppedAt = i.stopped_at || i.disabled_at;
        const disabledAt = stoppedAt ? agyOpsTime(stoppedAt) : '—';
        const lifetime = i.created_at && stoppedAt
            ? agyOpsDuration(stoppedAt - i.created_at) : '—';
        const usedTokens = Number(i.tokens_7d || 0);
        const usedCalls = Number(i.calls_7d || 0);
        return `<tr>
            <td>${i.email ? `<div class="mail">${agyOpsEsc(i.email)}</div>` : ''}<div class="file">${agyOpsEsc(i.credential)}</div></td>
            <td><span class="ops-pill ${cls}">${agyOpsEsc(label)}</span></td>
            <td>${disabledAt}</td>
            <td>${lifetime}</td>
            <td>${(usedTokens || usedCalls)
                ? `<div class="mono">${agyOpsTokens(usedTokens)} token</div><div class="file">${Number(usedCalls || 0).toLocaleString()} 次调用</div>`
                : '<span style="color:#bdc1d6">近 7 天无调用</span>'}</td>
            <td class="file" title="公平轮转的分发计数：新号导入时会被追平到池前沿，不代表本号用量">${Number(i.call_count || 0).toLocaleString()}</td>
            <td class="mono">${agyOpsEsc(i.egress_ip || '—')}</td>
            <td>${ipState}</td>
            <td><button type="button" class="ops-mini-btn" onclick="agyOpsOpenTimeline('${agyOpsEsc(i.credential)}')">时间线</button></td>
        </tr>`;
    }).join('');
    host.innerHTML = `<table class="ops-table"><thead><tr>
        <th>账号 / 凭证</th><th>类别</th><th>停用时间</th><th>存活时长</th><th>近 7 天用量</th><th>轮转计数</th><th>原出口 IP</th><th>IP 状态</th><th>操作</th>
    </tr></thead><tbody>${body}</tbody></table>`;
}

/* ---------------- 标签页钩子 ---------------- */

function openAgyOpsTab(tabId, button) {
    if (typeof switchTab === 'function') switchTab(tabId, button);
    if (tabId === 'ip-pool') loadIpPool();
    if (tabId === 'quarantine') loadQuarantine();
}

/* ---------------- 账号时间线（浮层） ---------------- */

const AGY_OPS_EVENT_LABEL = {
    imported: '导入', warmup: '养号', first_call: '首次调用', '403': '403',
    released: '释放出口', disabled: '停用',
};

function agyOpsCloseTimeline() {
    const mask = document.getElementById('agyOpsTimelineMask');
    if (mask) mask.remove();
}

async function agyOpsOpenTimeline(credential) {
    agyOpsCloseTimeline();
    const mask = document.createElement('div');
    mask.id = 'agyOpsTimelineMask';
    mask.className = 'ops-modal-mask';
    mask.innerHTML = `<div class="ops-modal" role="dialog" aria-modal="true" aria-label="账号时间线">
        <div class="ops-modal-head">
            <div><strong>${agyOpsEsc(credential)}</strong><div class="ops-note">正在读取时间线…</div></div>
            <button type="button" class="ops-mini-btn" onclick="agyOpsCloseTimeline()">关闭</button>
        </div>
        <div class="ops-modal-body" id="agyOpsTimelineBody"><div class="ops-empty">加载中…</div></div>
    </div>`;
    mask.addEventListener('click', (event) => { if (event.target === mask) agyOpsCloseTimeline(); });
    document.addEventListener('keydown', function onKey(event) {
        if (event.key === 'Escape') { agyOpsCloseTimeline(); document.removeEventListener('keydown', onKey); }
    });
    document.body.appendChild(mask);

    const body = document.getElementById('agyOpsTimelineBody');
    try {
        const response = await fetch(`./antigravity/accounts/${encodeURIComponent(credential)}/timeline`, { headers: getAuthHeaders() });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '读取时间线失败');
        const events = data.events || [];
        body.innerHTML = events.length ? `<ol class="ops-timeline">${events.map((e) => `
            <li class="is-${agyOpsEsc(e.kind)}">
                <span class="ops-timeline-time">${agyOpsTime(e.at)}</span>
                <span class="ops-timeline-dot"></span>
                <div><strong>${agyOpsEsc(AGY_OPS_EVENT_LABEL[e.kind] || e.title || e.kind)}</strong>
                ${e.detail ? `<div class="ops-note">${agyOpsEsc(e.detail)}</div>` : ''}</div>
            </li>`).join('')}</ol>` : '<div class="ops-empty">暂无事件</div>';
    } catch (err) {
        body.innerHTML = `<div class="ops-error">${agyOpsEsc(err.message || err)}</div>`;
    }
}
