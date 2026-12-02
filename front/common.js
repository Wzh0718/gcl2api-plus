// =====================================================================
// GCLI2API 控制面板公共JavaScript模块
// =====================================================================

// 全局容错：非 JSON / 空响应体（例如部署/重启期间 hypercorn 返回的纯文本 503、
// 反代返回的 HTML 错误页）不再抛出 "Unexpected end of JSON input"，
// 而是给出带 HTTP 状态码和文本摘要的可读错误。
(function installJsonSafetyNet() {
    if (Response.prototype.__jsonSafetyNetInstalled) return;
    const nativeJson = Response.prototype.json;
    Response.prototype.json = async function () {
        let text = '';
        try {
            text = await this.clone().text();
        } catch (_) {
            // 无法读取响应体时退回原生行为
            return nativeJson.apply(this, arguments);
        }
        if (text.trim() === '') {
            throw new Error(`服务器返回空响应（HTTP ${this.status}）`);
        }
        try {
            return JSON.parse(text);
        } catch (_) {
            const snippet = text.trim().replace(/\s+/g, ' ').slice(0, 120);
            throw new Error(`服务器返回非 JSON 响应（HTTP ${this.status}）：${snippet}`);
        }
    };
    Response.prototype.__jsonSafetyNetInstalled = true;
})();

// =====================================================================
// 全局状态管理
// =====================================================================
const AppState = {
    // 认证相关
    authToken: '',
    authInProgress: false,
    currentProjectId: '',

    // Antigravity认证
    antigravityAuthState: null,
    antigravityAuthInProgress: false,

    // 凭证管理
    creds: createCredsManager('normal'),
    antigravityCreds: createCredsManager('antigravity'),

    // Antigravity 额度总览（额度模型选择器：选模型后列表内联显示各凭证额度）
    antigravityQuotaOverview: {
        selectedModel: '',
        data: {},        // filename -> {success, models, groups, error}
        models: [],      // 已知模型并集（填充下拉框候选）
        modelsLoading: false,  // 模型候选列表加载中
        fetchedAt: 0,
        loading: false,  // 全量额度数据加载中
    },

    // 文件上传
    uploadFiles: createUploadManager('normal'),
    antigravityUploadFiles: createUploadManager('antigravity'),

    // 配置管理
    currentConfig: {},
    envLockedFields: new Set(),
    proxyGroups: [],
    proxyGroupsLoaded: false,
    antigravityWarmup: { accounts: {}, ip_groups: {}, defaults: {}, ban_age: null },

    // 日志管理
    logWebSocket: null,
    allLogs: [],
    filteredLogs: [],
    currentLogFilter: 'all',

    // 使用统计
    usageStatsData: {},

    // Token 计费自动刷新
    billingRefreshInterval: null,
    billingRefreshInFlight: false,

    // 调用统计自动刷新
    statsRefreshInterval: null,

    // 下游密钥分发
    apiKeyItems: [],
    apiKeysLoading: false,
    apiKeyAccounts: null,
    apiKeyPolicyModels: null,

    // 冷却倒计时
    cooldownTimerInterval: null
};

// =====================================================================
// 凭证管理器工厂
// =====================================================================
function createCredsManager(type) {
    const modeParam = type === 'antigravity' ? 'mode=antigravity' : 'mode=geminicli';

    return {
        type: type,
        data: {},
        filteredData: {},
        currentPage: 1,
        pageSize: 20,
        selectedFiles: new Set(),
        totalCount: 0,
        currentStatusFilter: 'all',
        currentErrorCodeFilter: 'all',
        currentCooldownFilter: 'all',
        currentPreviewFilter: 'all',
        currentTierFilter: 'all',
        statsData: { total: 0, normal: 0, disabled: 0 },

        // API端点
        getEndpoint: (action) => {
            const endpoints = {
                status: `./creds/status`,
                action: `./creds/action`,
                batchAction: `./creds/batch-action`,
                download: `./creds/download`,
                downloadAll: `./creds/download-all`,
                detail: `./creds/detail`,
                fetchEmail: `./creds/fetch-email`,
                refreshAllEmails: `./creds/refresh-all-emails`,
                deduplicate: `./creds/deduplicate-by-email`,
                verifyProject: `./creds/verify-project`,
                quota: `./creds/quota`
            };
            return endpoints[action] || '';
        },

        // 获取mode参数
        getModeParam: () => modeParam,

        // DOM元素ID前缀
        getElementId: (suffix) => {
            // 普通凭证的ID首字母小写,如 credsLoading
            // Antigravity的ID是 antigravity + 首字母大写,如 antigravityCredsLoading
            if (type === 'antigravity') {
                return 'antigravity' + suffix.charAt(0).toUpperCase() + suffix.slice(1);
            }
            return suffix.charAt(0).toLowerCase() + suffix.slice(1);
        },

        // 刷新凭证列表
        async refresh() {
            const loading = document.getElementById(this.getElementId('CredsLoading'));
            const list = document.getElementById(this.getElementId('CredsList'));

            try {
                loading.style.display = 'block';
                list.innerHTML = '';

                const offset = (this.currentPage - 1) * this.pageSize;
                const errorCodeFilter = this.currentErrorCodeFilter || 'all';
                const cooldownFilter = this.currentCooldownFilter || 'all';
                const previewFilter = this.currentPreviewFilter || 'all';
                const tierFilter = this.currentTierFilter || 'all';
                const response = await fetch(
                    `${this.getEndpoint('status')}?offset=${offset}&limit=${this.pageSize}&status_filter=${this.currentStatusFilter}&error_code_filter=${errorCodeFilter}&cooldown_filter=${cooldownFilter}&preview_filter=${previewFilter}&tier_filter=${tierFilter}&${this.getModeParam()}`,
                    { headers: getAuthHeaders() }
                );

                const data = await response.json();

                if (response.ok) {
                    this.data = {};
                    data.items.forEach(item => {
                        this.data[item.filename] = {
                            filename: item.filename,
                            status: {
                                disabled: item.disabled,
                                error_codes: item.error_codes || [],
                                last_success: item.last_success,
                            },
                            user_email: item.user_email,
                            account_usage: item.account_usage,
                            model_cooldowns: item.model_cooldowns || {},
                            preview: item.preview,
                            tier: item.tier || null,
                            enable_credit: !!item.enable_credit,
                            request_concurrency: item.request_concurrency,
                            request_concurrency_override: item.request_concurrency_override,
                            image_task_concurrency: item.image_task_concurrency,
                            proxy_mode: item.proxy_mode || 'inherit',
                            proxy_group_id: item.proxy_group_id || null,
                            bound_proxy_node_id: item.bound_proxy_node_id || null,
                            bound_proxy_node_name: item.bound_proxy_node_name || null,
                            proxy_502_warning: item.proxy_502_warning || null,
                            transient_hold_until: Number(item.transient_hold_until || 0),
                            egress_ip: item.egress_ip || null,
                            egress_country: item.egress_country || null,
                            binding_status: item.binding_status || 'unchecked',
                            eligibility_status: item.eligibility_status || 'unchecked',
                            eligibility_checked_at: item.eligibility_checked_at || null,
                            last_403_category: item.last_403_category || null
                        };
                    });

                    this.totalCount = data.total;
                    // 使用后端返回的全局统计数据
                    if (data.stats) {
                        this.statsData = data.stats;
                    } else {
                        // 兼容旧版本后端
                        this.calculateStats();
                    }
                    this.updateStatsDisplay();
                    this.filteredData = this.data;
                    if (type === 'antigravity') {
                        await loadAntigravityWarmupOverview(false);
                    }
                    this.renderList();
                    this.updatePagination();

                    if (type === 'antigravity') {
                        // 列表就绪后立即预加载模型候选，并刷新额度汇总条
                        maybePreloadAntigravityQuotaModels();
                        renderAntigravityQuotaSummary();
                    }

                    let msg = `已加载 ${data.total} 个${type === 'antigravity' ? 'Antigravity' : ''}凭证文件`;
                    if (this.currentStatusFilter !== 'all') {
                        msg += ` (筛选: ${this.currentStatusFilter === 'enabled' ? '仅启用' : '仅禁用'})`;
                    }
                    showStatus(msg, 'success');
                } else {
                    showStatus(`加载失败: ${data.detail || data.error || '未知错误'}`, 'error');
                }
            } catch (error) {
                showStatus(`网络错误: ${error.message}`, 'error');
            } finally {
                loading.style.display = 'none';
            }
        },

        // 计算统计数据（仅用于兼容旧版本后端）
        calculateStats() {
            this.statsData = { total: this.totalCount, normal: 0, disabled: 0 };
            Object.values(this.data).forEach(credInfo => {
                if (credInfo.status.disabled) {
                    this.statsData.disabled++;
                } else {
                    this.statsData.normal++;
                }
            });
        },

        // 更新统计显示
        updateStatsDisplay() {
            document.getElementById(this.getElementId('StatTotal')).textContent = this.statsData.total;
            document.getElementById(this.getElementId('StatNormal')).textContent = this.statsData.normal;
            document.getElementById(this.getElementId('StatDisabled')).textContent = this.statsData.disabled;
        },

        // 渲染凭证列表
        renderList() {
            const list = document.getElementById(this.getElementId('CredsList'));
            list.innerHTML = '';

            const entries = Object.entries(this.filteredData);

            if (entries.length === 0) {
                const msg = this.totalCount === 0 ? '暂无凭证文件' : '当前筛选条件下暂无数据';
                list.innerHTML = `<p style="text-align: center; color: #666;">${msg}</p>`;
                document.getElementById(this.getElementId('PaginationContainer')).style.display = 'none';
                return;
            }

            entries.forEach(([, credInfo]) => {
                list.appendChild(createCredCard(credInfo, this));
            });

            document.getElementById(this.getElementId('PaginationContainer')).style.display =
                this.getTotalPages() > 1 ? 'flex' : 'none';
            this.updateBatchControls();
        },

        // 获取总页数
        getTotalPages() {
            return Math.ceil(this.totalCount / this.pageSize);
        },

        // 更新分页信息
        updatePagination() {
            const totalPages = this.getTotalPages();
            const startItem = (this.currentPage - 1) * this.pageSize + 1;
            const endItem = Math.min(this.currentPage * this.pageSize, this.totalCount);

            document.getElementById(this.getElementId('PaginationInfo')).textContent =
                `第 ${this.currentPage} 页，共 ${totalPages} 页 (显示 ${startItem}-${endItem}，共 ${this.totalCount} 项)`;

            document.getElementById(this.getElementId('PrevPageBtn')).disabled = this.currentPage <= 1;
            document.getElementById(this.getElementId('NextPageBtn')).disabled = this.currentPage >= totalPages;
        },

        // 切换页面
        changePage(direction) {
            const newPage = this.currentPage + direction;
            if (newPage >= 1 && newPage <= this.getTotalPages()) {
                this.currentPage = newPage;
                this.refresh();
            }
        },

        // 改变每页大小
        changePageSize() {
            this.pageSize = parseInt(document.getElementById(this.getElementId('PageSizeSelect')).value);
            this.currentPage = 1;
            this.refresh();
        },

        // 应用状态筛选
        applyStatusFilter() {
            this.currentStatusFilter = document.getElementById(this.getElementId('StatusFilter')).value;
            const errorCodeFilterEl = document.getElementById(this.getElementId('ErrorCodeFilter'));
            const cooldownFilterEl = document.getElementById(this.getElementId('CooldownFilter'));
            const previewFilterEl = document.getElementById(this.getElementId('PreviewFilter'));
            const tierFilterEl = document.getElementById(this.getElementId('TierFilter'));
            this.currentErrorCodeFilter = errorCodeFilterEl ? errorCodeFilterEl.value : 'all';
            this.currentCooldownFilter = cooldownFilterEl ? cooldownFilterEl.value : 'all';
            this.currentPreviewFilter = previewFilterEl ? previewFilterEl.value : 'all';
            this.currentTierFilter = tierFilterEl ? tierFilterEl.value : 'all';
            this.currentPage = 1;
            this.refresh();
        },

        // 更新批量控件
        updateBatchControls() {
            const selectedCount = this.selectedFiles.size;
            document.getElementById(this.getElementId('SelectedCount')).textContent = `已选择 ${selectedCount} 项`;

            const batchBtnNames = ['Enable', 'Disable', 'Delete', 'Verify', 'Preview'];
            if (this.type === 'antigravity') {
                batchBtnNames.push('EnableCredit');
                batchBtnNames.push('DisableCredit');
                batchBtnNames.push('ProxyGroup');
                batchBtnNames.push('NetworkHealth');
                batchBtnNames.push('WarmupStart');
                batchBtnNames.push('WarmupCancel');
                batchBtnNames.push('MessageTest');
            }
            const batchBtns = batchBtnNames.map(action =>
                document.getElementById(this.getElementId(`Batch${action}Btn`))
            );
            batchBtns.forEach(btn => {
                if (btn) btn.disabled = selectedCount === 0 || btn.getAttribute('aria-busy') === 'true';
            });

            const selectAllCheckbox = document.getElementById(this.getElementId('SelectAllCheckbox'));
            if (!selectAllCheckbox) return;

            const checkboxes = document.querySelectorAll(`.${this.getElementId('file-checkbox')}`);
            const currentPageSelectedCount = Array.from(checkboxes)
                .filter(cb => this.selectedFiles.has(cb.getAttribute('data-filename'))).length;

            if (currentPageSelectedCount === 0) {
                selectAllCheckbox.indeterminate = false;
                selectAllCheckbox.checked = false;
            } else if (currentPageSelectedCount === checkboxes.length) {
                selectAllCheckbox.indeterminate = false;
                selectAllCheckbox.checked = true;
            } else {
                selectAllCheckbox.indeterminate = true;
            }

            checkboxes.forEach(cb => {
                cb.checked = this.selectedFiles.has(cb.getAttribute('data-filename'));
            });
        },

        // 凭证操作
        async action(filename, action) {
            try {
                const response = await fetch(`${this.getEndpoint('action')}?${this.getModeParam()}`, {
                    method: 'POST',
                    headers: getAuthHeaders(),
                    body: JSON.stringify({ filename, action })
                });

                const data = await response.json();

                if (response.ok) {
                    showStatus(data.message || `操作成功: ${action}`, 'success');
                    await this.refresh();
                } else {
                    showStatus(`操作失败: ${data.detail || data.error || '未知错误'}`, 'error');
                }
            } catch (error) {
                showStatus(`网络错误: ${error.message}`, 'error');
            }
        },

        // 批量操作
        async batchAction(action) {
            const selectedFiles = Array.from(this.selectedFiles);

            if (selectedFiles.length === 0) {
                showStatus('请先选择要操作的文件', 'error');
                return;
            }

            const actionNames = {
                enable: '启用',
                disable: '禁用',
                delete: '删除',
                enable_credit: '开启积分',
                disable_credit: '关闭积分'
            };
            const actionLabel = actionNames[action] || action;
            const confirmMsg = action === 'delete'
                ? `确定要删除选中的 ${selectedFiles.length} 个文件吗？\n注意：此操作不可恢复！`
                : `确定要${actionLabel}选中的 ${selectedFiles.length} 个文件吗？`;

            if (!confirm(confirmMsg)) return;

            try {
                showStatus(`正在执行批量${actionLabel}操作...`, 'info');

                const response = await fetch(`${this.getEndpoint('batchAction')}?${this.getModeParam()}`, {
                    method: 'POST',
                    headers: getAuthHeaders(),
                    body: JSON.stringify({ action, filenames: selectedFiles })
                });

                const data = await response.json();

                if (response.ok) {
                    const successCount = data.success_count || data.succeeded;
                    showStatus(`批量操作完成：成功处理 ${successCount}/${selectedFiles.length} 个文件`, 'success');
                    this.selectedFiles.clear();
                    this.updateBatchControls();
                    await this.refresh();
                } else {
                    showStatus(`批量操作失败: ${data.detail || data.error || '未知错误'}`, 'error');
                }
            } catch (error) {
                showStatus(`批量操作网络错误: ${error.message}`, 'error');
            }
        }
    };
}

// =====================================================================
// 文件上传管理器工厂
// =====================================================================
function createUploadManager(type) {
    const modeParam = type === 'antigravity' ? 'mode=antigravity' : 'mode=geminicli';
    const endpoint = `./creds/upload?${modeParam}`;

    return {
        type: type,
        selectedFiles: [],

        getElementId: (suffix) => {
            // 普通上传的ID首字母小写,如 fileList
            // Antigravity的ID是 antigravity + 首字母大写,如 antigravityFileList
            if (type === 'antigravity') {
                return 'antigravity' + suffix.charAt(0).toUpperCase() + suffix.slice(1);
            }
            return suffix.charAt(0).toLowerCase() + suffix.slice(1);
        },

        handleFileSelect(event) {
            this.addFiles(Array.from(event.target.files));
        },

        addFiles(files) {
            files.forEach(file => {
                const isValid = file.type === 'application/json' || file.name.endsWith('.json') ||
                    file.type === 'application/zip' || file.name.endsWith('.zip');

                if (isValid) {
                    if (!this.selectedFiles.find(f => f.name === file.name && f.size === file.size)) {
                        this.selectedFiles.push(file);
                    }
                } else {
                    showStatus(`文件 ${file.name} 格式不支持，只支持JSON和ZIP文件`, 'error');
                }
            });
            this.updateFileList();
        },

        updateFileList() {
            const list = document.getElementById(this.getElementId('FileList'));
            const section = document.getElementById(this.getElementId('FileListSection'));

            if (!list || !section) {
                console.warn('File list elements not found:', this.getElementId('FileList'));
                return;
            }

            if (this.selectedFiles.length === 0) {
                section.classList.add('hidden');
                return;
            }

            section.classList.remove('hidden');
            list.innerHTML = '';

            this.selectedFiles.forEach((file, index) => {
                const isZip = file.name.endsWith('.zip');
                const fileIcon = isZip ? '📦' : '📄';
                const fileType = isZip ? ' (ZIP压缩包)' : ' (JSON文件)';

                const fileItem = document.createElement('div');
                fileItem.className = 'file-item';
                fileItem.innerHTML = `
                    <div>
                        <span class="file-name">${fileIcon} ${file.name}</span>
                        <span class="file-size">(${formatFileSize(file.size)}${fileType})</span>
                    </div>
                    <button class="remove-btn" onclick="${type === 'antigravity' ? 'removeAntigravityFile' : 'removeFile'}(${index})">删除</button>
                `;
                list.appendChild(fileItem);
            });
        },

        removeFile(index) {
            this.selectedFiles.splice(index, 1);
            this.updateFileList();
        },

        clearFiles() {
            this.selectedFiles = [];
            this.updateFileList();
        },

        async upload() {
            if (this.selectedFiles.length === 0) {
                showStatus('请选择要上传的文件', 'error');
                return;
            }

            const progressSection = document.getElementById(this.getElementId('UploadProgressSection'));
            const progressFill = document.getElementById(this.getElementId('ProgressFill'));
            const progressText = document.getElementById(this.getElementId('ProgressText'));

            progressSection.classList.remove('hidden');

            const formData = new FormData();
            this.selectedFiles.forEach(file => formData.append('files', file));

            if (this.selectedFiles.some(f => f.name.endsWith('.zip'))) {
                showStatus('正在上传并解压ZIP文件...', 'info');
            }

            try {
                const xhr = new XMLHttpRequest();
                xhr.timeout = 300000; // 5分钟

                xhr.upload.onprogress = (event) => {
                    if (event.lengthComputable) {
                        const percent = (event.loaded / event.total) * 100;
                        progressFill.style.width = percent + '%';
                        progressText.textContent = Math.round(percent) + '%';
                    }
                };

                xhr.onload = () => {
                    if (xhr.status === 200) {
                        try {
                            const data = JSON.parse(xhr.responseText);
                            showStatus(`成功上传 ${data.uploaded_count} 个${type === 'antigravity' ? 'Antigravity' : ''}文件`, 'success');
                            this.clearFiles();
                            progressSection.classList.add('hidden');
                        } catch (e) {
                            showStatus('上传失败: 服务器响应格式错误', 'error');
                        }
                    } else {
                        try {
                            const error = JSON.parse(xhr.responseText);
                            showStatus(`上传失败: ${error.detail || error.error || '未知错误'}`, 'error');
                        } catch (e) {
                            showStatus(`上传失败: HTTP ${xhr.status}`, 'error');
                        }
                    }
                };

                xhr.onerror = () => {
                    showStatus(`上传失败：连接中断 - 可能原因：文件过多(${this.selectedFiles.length}个)或网络不稳定。建议分批上传。`, 'error');
                    progressSection.classList.add('hidden');
                };

                xhr.ontimeout = () => {
                    showStatus('上传失败：请求超时 - 文件处理时间过长，请减少文件数量或检查网络连接', 'error');
                    progressSection.classList.add('hidden');
                };

                xhr.open('POST', endpoint);
                xhr.setRequestHeader('Authorization', `Bearer ${AppState.authToken}`);
                xhr.send(formData);
            } catch (error) {
                showStatus(`上传失败: ${error.message}`, 'error');
            }
        }
    };
}

// =====================================================================
// 工具函数
// =====================================================================
function showStatus(message, type = 'info') {
    const statusSection = document.getElementById('statusSection');
    if (statusSection) {
        // 清除之前的定时器
        if (window._statusTimeout) {
            clearTimeout(window._statusTimeout);
        }

        // 创建新的 toast
        statusSection.innerHTML = `<div class="status ${type}">${message}</div>`;
        const statusDiv = statusSection.querySelector('.status');

        // 强制重绘以触发动画
        statusDiv.offsetHeight;
        statusDiv.classList.add('show');

        // 3秒后淡出并移除
        window._statusTimeout = setTimeout(() => {
            statusDiv.classList.add('fade-out');
            setTimeout(() => {
                statusSection.innerHTML = '';
            }, 300); // 等待淡出动画完成
        }, 3000);
    } else {
        showMessageModal('提示', message, 'info');
    }
}

// 将文本中的链接转换为可点击的HTML链接
function linkifyText(text) {
    if (!text) return text;

    // 匹配 http://, https:// 和 www. 开头的链接，排除常见的标点符号
    const urlPattern = /(https?:\/\/[^\s"'<>()[\]{}]+)|(www\.[^\s"'<>()[\]{}]+)/gi;

    return text.replace(urlPattern, function(url) {
        let href = url;
        // 如果是 www. 开头，添加 https://
        if (url.startsWith('www.')) {
            href = 'https://' + url;
        }

        return `<a href="${href}" target="_blank" rel="noopener noreferrer" class="message-link" onclick="event.stopPropagation()" title="点击打开链接\n右键复制链接">${url}</a>`;
    });
}

// 显示增强的消息模态框（支持链接高亮）
function showMessageModal(title, message, type = 'info') {
    // 创建模态框
    const modal = document.createElement('div');
    modal.className = 'message-modal-overlay';
    modal.innerHTML = `
        <div class="message-modal ${type}">
            <div class="message-modal-header">
                <h3>${title}</h3>
                <button class="message-modal-close" onclick="this.closest('.message-modal-overlay').remove()">&times;</button>
            </div>
            <div class="message-modal-body">
                ${linkifyText(message).replace(/\n/g, '<br>')}
            </div>
            <div class="message-modal-footer">
                <button class="message-modal-btn" onclick="this.closest('.message-modal-overlay').remove()">关闭</button>
            </div>
        </div>
    `;

    // 添加到页面
    document.body.appendChild(modal);

    // 点击遮罩层关闭
    modal.addEventListener('click', function(e) {
        if (e.target === modal) {
            modal.remove();
        }
    });

    // ESC 键关闭
    const escHandler = function(e) {
        if (e.key === 'Escape') {
            modal.remove();
            document.removeEventListener('keydown', escHandler);
        }
    };
    document.addEventListener('keydown', escHandler);
}

function getAuthHeaders() {
    return {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${AppState.authToken}`
    };
}

async function loadProxyGroups({ silent = false } = {}) {
    try {
        const response = await fetch('./proxy-groups', { headers: getAuthHeaders() });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '读取代理组失败');
        AppState.proxyGroups = data.items || [];
        AppState.proxyGroupsLoaded = true;
        renderProxyGroups();
        return AppState.proxyGroups;
    } catch (error) {
        const summary = document.getElementById('proxyGroupSummary');
        if (summary) summary.textContent = `代理组加载失败：${error.message}`;
        if (!silent) showStatus(`代理组加载失败: ${error.message}`, 'error');
        return [];
    }
}

function proxyGroupName(groupId) {
    const group = AppState.proxyGroups.find(item => Number(item.id) === Number(groupId));
    return group ? group.name : `代理组 #${groupId}`;
}

function renderProxyGroups() {
    const list = document.getElementById('proxyGroupList');
    const summary = document.getElementById('proxyGroupSummary');
    const importSelect = document.getElementById('proxyImportGroupId');
    const groups = AppState.proxyGroups || [];
    // 代理组变化时，同步 Refresh Token 导入面板的代理下拉框
    syncAntigravityRefreshTokenProxy();
    if (summary) {
        const nodeCount = groups.reduce((total, group) => total + Number(group.node_count || 0), 0);
        const accountCount = groups.reduce((total, group) => total + Number(group.assigned_account_count || 0), 0);
        summary.textContent = `${groups.length} 个代理组 · ${nodeCount} 个节点 · ${accountCount} 个已绑定账号`;
    }
    if (importSelect) {
        const currentValue = importSelect.value;
        importSelect.innerHTML = '<option value="">选择代理组</option>' + groups.map(group =>
            `<option value="${group.id}">${escapeHtml(group.name)} (${group.enabled_node_count || 0}/${group.node_count || 0})</option>`
        ).join('');
        if (groups.some(group => String(group.id) === currentValue)) importSelect.value = currentValue;
    }
    if (!list) return;
    if (!groups.length) {
        list.innerHTML = '<div class="proxy-empty"><strong>还没有代理组</strong><span>创建代理组后，可实时导入节点并批量绑定 Antigravity 账号。</span></div>';
        return;
    }
    list.innerHTML = groups.map(group => {
        const nodes = (group.nodes || []).slice(0, 3).map(node =>
            `<span class="proxy-node-chip">${escapeHtml(node.name || '节点')} · ${escapeHtml(node.proxy_url || '')}</span>`
        ).join('');
        return `<article class="proxy-group-card">
            <div class="proxy-group-card-head">
                <div><h5>${escapeHtml(group.name)}</h5><p>${escapeHtml(group.description || '未填写说明')}</p></div>
                <span class="proxy-health ${group.enabled ? 'online' : 'offline'}">${group.enabled ? '启用' : '停用'}</span>
            </div>
            <div class="proxy-group-metrics">
                <span><strong>${group.enabled_node_count || 0}</strong> 可用节点</span>
                <span><strong>${group.assigned_account_count || 0}</strong> 绑定账号</span>
                <span><strong>${escapeHtml(group.strategy || 'round_robin')}</strong> 策略</span>
                ${group.exclusive_assignment ? '<span><strong>独占</strong> 一账号一 IP</span>' : ''}
            </div>
            ${group.expiry_known_node_count ? `<p>到期前 24 小时自动切换 · ${Number(group.expiring_node_count || 0)} 个即将到期 · ${Number(group.expired_node_count || 0)} 个已过期</p>` : ''}
            ${group.expiry_replacement_shortage ? `<p role="status">${Number(group.expiry_replacement_shortage)} 个账号缺少有效备用 IP，请续费或导入更晚到期的节点；现有 IP 将保留至到期。</p>` : ''}
            <div class="proxy-node-preview">${nodes || '<span class="proxy-node-chip muted">等待导入节点</span>'}</div>
            <div class="proxy-card-actions">
                <button type="button" onclick="selectProxyGroupForImport(${group.id})">导入节点</button>
                <button type="button" class="danger" onclick="deleteProxyGroup(${group.id})">删除</button>
            </div>
        </article>`;
    }).join('');
}

async function createProxyGroup() {
    const name = document.getElementById('proxyGroupName')?.value.trim();
    const description = document.getElementById('proxyGroupDescription')?.value.trim() || '';
    const strategy = document.getElementById('proxyGroupStrategy')?.value || 'round_robin';
    const exclusiveAssignment = Boolean(document.getElementById('proxyGroupExclusive')?.checked);
    if (!name) {
        showStatus('请填写代理组名称', 'error');
        return;
    }
    try {
        const response = await fetch('./proxy-groups', {
            method: 'POST', headers: getAuthHeaders(), body: JSON.stringify({
                name, description, strategy, exclusive_assignment: exclusiveAssignment
            })
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '创建代理组失败');
        document.getElementById('proxyGroupName').value = '';
        document.getElementById('proxyGroupDescription').value = '';
        await loadProxyGroups({ silent: true });
        const select = document.getElementById('proxyImportGroupId');
        if (select) select.value = String(data.id);
        showStatus(`代理组“${data.name}”已创建，可立即导入节点`, 'success');
    } catch (error) {
        showStatus(`创建代理组失败: ${error.message}`, 'error');
    }
}

function selectProxyGroupForImport(groupId) {
    const select = document.getElementById('proxyImportGroupId');
    if (select) select.value = String(groupId);
    document.getElementById('proxyImportContent')?.focus();
}

async function importProxyGroupNodes() {
    const groupId = Number(document.getElementById('proxyImportGroupId')?.value || 0);
    const content = document.getElementById('proxyImportContent')?.value.trim();
    const replace = Boolean(document.getElementById('proxyImportReplace')?.checked);
    if (!groupId || !content) {
        showStatus('请选择代理组并填写代理节点', 'error');
        return;
    }
    try {
        const response = await fetch(`./proxy-groups/${groupId}/import`, {
            method: 'POST', headers: getAuthHeaders(), body: JSON.stringify({ content, replace })
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '导入代理失败');
        document.getElementById('proxyImportContent').value = '';
        await loadProxyGroups({ silent: true });
        showStatus(`实时导入完成：新增 ${data.imported_count}，更新 ${data.updated_count}`, 'success');
    } catch (error) {
        showStatus(`导入代理失败: ${error.message}`, 'error');
    }
}

async function deleteProxyGroup(groupId) {
    const groupName = proxyGroupName(groupId);
    if (!confirm(`确定删除代理组“${groupName}”吗？\n仍被账号使用的代理组不会被删除。`)) return;
    try {
        const response = await fetch(`./proxy-groups/${groupId}`, { method: 'DELETE', headers: getAuthHeaders() });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '删除代理组失败');
        await loadProxyGroups({ silent: true });
        showStatus('代理组已删除', 'success');
    } catch (error) {
        showStatus(`删除代理组失败: ${error.message}`, 'error');
    }
}

async function openProxyPolicyDialog({ filename = null, filenames = null } = {}) {
    await loadProxyGroups({ silent: true });
    let current = { proxy_mode: 'inherit', proxy_group_id: null };
    if (filename) {
        const response = await fetch(`./creds/${encodeURIComponent(filename)}/network?mode=antigravity`, { headers: getAuthHeaders() });
        current = await response.json();
        if (!response.ok) {
            showStatus(`读取账号代理失败: ${current.detail || '未知错误'}`, 'error');
            return;
        }
    }
    document.getElementById('proxyPolicyDialog')?.remove();
    const dialog = document.createElement('dialog');
    dialog.id = 'proxyPolicyDialog';
    dialog.className = 'proxy-policy-dialog';
    const targetFiles = filenames || (filename ? [filename] : []);
    const groupOptions = AppState.proxyGroups.map(group =>
        `<option value="${group.id}" ${Number(current.proxy_group_id) === Number(group.id) ? 'selected' : ''}>${escapeHtml(group.name)} · ${group.enabled_node_count || 0} 可用节点</option>`
    ).join('');
    dialog.innerHTML = `<form method="dialog" class="proxy-policy-form">
        <div class="proxy-dialog-head"><div><span class="proxy-dialog-kicker">NETWORK POLICY</span><h3>${filename ? escapeHtml(filename) : `批量切换 ${targetFiles.length} 个账号`}</h3></div><button value="cancel" class="proxy-dialog-close" aria-label="关闭">×</button></div>
        <p class="proxy-dialog-copy">配置会写入主数据库，下一次请求、Token 刷新和额度检查都会实时使用新代理，无需重启服务。</p>
        <label class="proxy-dialog-field"><span>代理策略</span><select id="proxyPolicyMode">
            <option value="inherit" ${current.proxy_mode === 'inherit' ? 'selected' : ''}>继承全局代理</option>
            <option value="group" ${current.proxy_mode === 'group' ? 'selected' : ''}>使用代理组</option>
            <option value="custom" ${current.proxy_mode === 'custom' ? 'selected' : ''}>账号专属代理</option>
            <option value="direct" ${current.proxy_mode === 'direct' ? 'selected' : ''}>强制直连</option>
        </select></label>
        <div id="proxyPolicyGroupField">
            <label class="proxy-dialog-field"><span>代理组</span><select id="proxyPolicyGroupId"><option value="">选择代理组</option>${groupOptions}</select></label>
            ${filename ? `<div class="proxy-dialog-field proxy-saved-field">
                <label for="proxyPolicyBoundUrl">当前绑定节点</label>
                <span id="proxyPolicyBoundName" class="proxy-address-hint"></span>
                <div class="proxy-address-control">
                    <input id="proxyPolicyBoundUrl" type="text" readonly aria-describedby="proxyPolicyGroupHint">
                    <button type="button" id="proxyPolicyRebind">更换同组节点</button>
                </div>
                <small id="proxyPolicyGroupHint" class="proxy-address-hint"></small>
                <small id="proxyPolicyRebindStatus" class="proxy-address-hint" role="status"></small>
            </div>` : '<p class="proxy-address-hint">保存后，所选账号将使用此代理组，按组策略绑定节点。</p>'}
        </div>
        <div id="proxyPolicyUrlField">
            ${current.proxy_mode === 'custom' && current.proxy_url ? `<div class="proxy-dialog-field proxy-saved-field">
                <label for="proxyPolicySavedUrl">已保存的专属代理</label>
                <div class="proxy-address-control">
                    <input id="proxyPolicySavedUrl" type="text" readonly spellcheck="false" aria-describedby="proxyPolicySavedHint">
                    <button type="button" id="proxyPolicyReveal" aria-controls="proxyPolicySavedUrl" aria-pressed="false">显示密码</button>
                </div>
                <small id="proxyPolicySavedHint" class="proxy-address-hint" aria-live="polite">密码已隐藏，可点击右侧按钮查看完整地址。</small>
            </div>` : ''}
            <label class="proxy-dialog-field"><span>${current.proxy_mode === 'custom' && current.proxy_url ? '替换代理 URL（留空保留原配置）' : '专属代理 URL'}</span><input id="proxyPolicyUrl" type="text" autocomplete="off" placeholder="http://user:pass@host:port 或 socks5://host:port"></label>
        </div>
        <div class="proxy-dialog-actions"><button value="cancel" class="secondary">取消</button><button type="button" id="proxyPolicySave">保存并实时生效</button></div>
    </form>`;
    document.body.appendChild(dialog);
    const savedUrlField = dialog.querySelector('#proxyPolicySavedUrl');
    if (savedUrlField) savedUrlField.value = current.proxy_url;
    const revealButton = dialog.querySelector('#proxyPolicyReveal');
    revealButton?.addEventListener('click', async () => {
        if (revealButton.getAttribute('aria-pressed') === 'true') {
            savedUrlField.value = current.proxy_url;
            dialog.querySelector('#proxyPolicySavedHint').textContent = '密码已隐藏，可点击右侧按钮查看完整地址。';
            revealButton.textContent = '显示密码';
            revealButton.setAttribute('aria-pressed', 'false');
            return;
        }
        revealButton.disabled = true;
        revealButton.textContent = '读取中…';
        revealButton.setAttribute('aria-busy', 'true');
        try {
            const response = await fetch(`./creds/${encodeURIComponent(filename)}/network/reveal`, {
                method: 'POST', headers: getAuthHeaders(), cache: 'no-store'
            });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '读取完整代理地址失败');
            if (!dialog.isConnected) return;
            savedUrlField.value = data.proxy_url || '';
            dialog.querySelector('#proxyPolicySavedHint').textContent = '已显示完整地址与密码，再次点击即可隐藏。';
            revealButton.setAttribute('aria-pressed', 'true');
        } catch (error) {
            showStatus(`读取完整代理地址失败: ${error.message}`, 'error');
        } finally {
            revealButton.disabled = false;
            revealButton.removeAttribute('aria-busy');
            revealButton.textContent = revealButton.getAttribute('aria-pressed') === 'true' ? '隐藏密码' : '显示密码';
        }
    });
    const modeField = dialog.querySelector('#proxyPolicyMode');
    const groupField = dialog.querySelector('#proxyPolicyGroupId');
    const rebindButton = dialog.querySelector('#proxyPolicyRebind');
    const saveButton = dialog.querySelector('#proxyPolicySave');
    const syncFields = () => {
        dialog.querySelector('#proxyPolicyGroupField').hidden = modeField.value !== 'group';
        dialog.querySelector('#proxyPolicyUrlField').hidden = modeField.value !== 'custom';
        if (rebindButton) {
            const sameGroup = current.proxy_mode === 'group' && Number(groupField.value) === Number(current.proxy_group_id);
            const bound = sameGroup && current.bound_proxy_node_id;
            dialog.querySelector('#proxyPolicyBoundName').textContent = sameGroup ? (current.bound_proxy_node_name || '尚未绑定节点') : '待保存新代理组';
            dialog.querySelector('#proxyPolicyBoundUrl').value = bound ? (current.bound_proxy_url || '') : '';
            dialog.querySelector('#proxyPolicyGroupHint').textContent = !sameGroup
                ? '先点击“保存并实时生效”切换代理组，再更换组内节点。'
                : bound ? '可从同组选择其他可用节点；无备用节点时保留原绑定。' : '下一次请求将按代理组策略自动绑定节点。';
            rebindButton.disabled = !bound;
        }
    };
    modeField.addEventListener('change', syncFields);
    groupField.addEventListener('change', () => {
        const status = dialog.querySelector('#proxyPolicyRebindStatus');
        if (status) status.textContent = '';
        syncFields();
    });
    rebindButton?.addEventListener('click', async () => {
        if (rebindButton.disabled || modeField.value !== 'group') return;
        const status = dialog.querySelector('#proxyPolicyRebindStatus');
        rebindButton.disabled = modeField.disabled = groupField.disabled = saveButton.disabled = true;
        rebindButton.textContent = '更换中…';
        status.textContent = '正在更换同组节点并检测出口…';
        try {
            const response = await fetch(`./creds/network-health/${encodeURIComponent(filename)}/rebind`, {
                method: 'POST', headers: getAuthHeaders()
            });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '更换节点失败');
            current = { ...current, ...data.network };
            if (dialog.isConnected) status.textContent = data.message || '同组节点已更换并保存。';
            await Promise.all([loadProxyGroups({ silent: true }), AppState.antigravityCreds.refresh()]);
        } catch (error) {
            if (dialog.isConnected) status.textContent = error.message;
        } finally {
            modeField.disabled = groupField.disabled = saveButton.disabled = false;
            rebindButton.textContent = '更换同组节点';
            syncFields();
        }
    });
    syncFields();
    dialog.querySelector('#proxyPolicySave').addEventListener('click', async () => {
        const proxyMode = modeField.value;
        const payload = {
            proxy_mode: proxyMode,
            proxy_group_id: proxyMode === 'group' ? Number(dialog.querySelector('#proxyPolicyGroupId').value || 0) : null,
            proxy_url: proxyMode === 'custom' ? dialog.querySelector('#proxyPolicyUrl').value.trim() : null
        };
        if (proxyMode === 'group' && !payload.proxy_group_id) return showStatus('请选择代理组', 'error');
        if (proxyMode === 'custom' && !payload.proxy_url && !(filename && current.proxy_mode === 'custom' && current.proxy_url)) return showStatus('请输入账号专属代理 URL', 'error');
        try {
            const response = filename
                ? await fetch(`./creds/${encodeURIComponent(filename)}/network?mode=antigravity`, { method: 'PATCH', headers: getAuthHeaders(), body: JSON.stringify(payload) })
                : await fetch('./creds/network/batch', { method: 'POST', headers: getAuthHeaders(), body: JSON.stringify({ ...payload, filenames: targetFiles }) });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '代理策略保存失败');
            dialog.close();
            dialog.remove();
            await Promise.all([loadProxyGroups({ silent: true }), AppState.antigravityCreds.refresh()]);
            showStatus(filename ? '账号代理策略已实时生效' : `已切换 ${data.updated_count} 个账号的代理策略`, 'success');
        } catch (error) {
            showStatus(`代理策略保存失败: ${error.message}`, 'error');
        }
    });
    dialog.addEventListener('close', () => {
        if (savedUrlField) savedUrlField.value = '';
        dialog.remove();
    }, { once: true });
    dialog.showModal();
}

function configureAntigravityNetwork(filename) {
    return openProxyPolicyDialog({ filename });
}

function _formatCheckStage(label, stage) {
    if (!stage) return `${label}：未执行`;
    if (stage.skipped) return `⏭ ${label}：已跳过（前序阶段未通过）`;
    if (stage.ok) {
        if (stage.note) return `✅ ${label}：通过（${stage.note}）`;
        if (stage.egress_ip) {
            const country = stage.egress_country ? ` / ${stage.egress_country}` : '';
            return `✅ ${label}：通过（${stage.egress_ip}${country}，资格 ${stage.eligibility_status || 'eligible'}）`;
        }
        return `✅ ${label}：通过`;
    }
    let detail = stage.error || stage.eligibility_reason || `状态码 ${stage.status_code || '未知'}`;
    if (stage.category) detail = `[${stage.category}] ${detail}`;
    return `❌ ${label}：${detail}`;
}

async function checkAntigravityNetworkHealth(filename, rebind = false) {
    const action = rebind ? 'rebind' : 'check';
    if (rebind && !confirm('更换此账号绑定的代理节点？将从同组选择其他可用节点，独占组不会占用其他账号的节点。')) return;
    try {
        showStatus(rebind ? '正在重绑并检测出口…' : '正在全链路检测（代理 → 出口资格 → 消息）…', 'info');
        const response = await fetch(
            `./creds/network-health/${encodeURIComponent(filename)}/${action}`,
            { method: 'POST', headers: getAuthHeaders() }
        );
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '检测失败');
        await AppState.antigravityCreds.refresh();
        if (data.rebound) {
            showStatus(data.message, data.check_status === 'passed' ? 'success' : 'info');
            if (data.check_status === 'failed') showMessageModal('节点已更换，检测未通过', data.message, 'error');
            return;
        }
        if (data.stages) {
            const summary = `文件: ${filename}\n\n${_formatCheckStage('① 代理测试', data.stages.proxy)}\n${_formatCheckStage('② 出口与地区资格', data.stages.health)}\n${_formatCheckStage('③ 消息测试', data.stages.message)}`;
            showStatus(data.ok ? '✅ 全链路检测通过' : '❌ 检测未通过', data.ok ? 'success' : 'error');
            showMessageModal(data.ok ? '检测通过' : '检测未通过', summary, data.ok ? 'success' : 'error');
            return;
        }
        const health = data.health || {};
        const ip = health.egress_ip || '未获取';
        const country = health.egress_country ? ` / ${health.egress_country}` : '';
        showStatus(
            `检测完成：${ip}${country}，资格 ${health.eligibility_status || 'unchecked'}`,
            health.eligibility_status === 'eligible' ? 'success' : 'error'
        );
    } catch (error) {
        // A new binding may already be saved even if its health check failed.
        if (rebind) await AppState.antigravityCreds.refresh();
        showStatus(`${rebind ? '重绑检测' : '出口检测'}失败: ${error.message}`, 'error');
    }
}

function _summarizeCheckFailure(data) {
    if (!data || !data.stages) return (data && data.detail) || '检测失败';
    const labels = { proxy: '代理测试', health: '出口资格', message: '消息测试' };
    for (const key of ['proxy', 'health', 'message']) {
        const stage = data.stages[key];
        if (stage && !stage.ok && !stage.skipped) {
            let detail = stage.error || stage.eligibility_reason || `状态码 ${stage.status_code || '未知'}`;
            if (stage.category) detail = `[${stage.category}] ${detail}`;
            return `${labels[key]}失败: ${detail}`.slice(0, 200);
        }
    }
    return '检测失败';
}

async function batchCheckAntigravityNetworkHealth() {
    const selectedFiles = Array.from(AppState.antigravityCreds.selectedFiles);
    if (!selectedFiles.length) {
        showStatus('请先选择要检测的 Antigravity 账号', 'error');
        return;
    }
    if (!confirm(`确定要批量检测 ${selectedFiles.length} 个Antigravity账号吗？\n\n每个账号将依次执行：出口/资格检测 → 消息测试（跳过代理测试）。\n失败账号将自动禁用，成功账号将自动恢复。`)) {
        return;
    }
    showStatus(`正在批量检测 ${selectedFiles.length} 个账号...`, 'info');
    let okCount = 0;
    let failCount = 0;
    const resultMessages = [];
    await Promise.all(selectedFiles.map(async (filename) => {
        try {
            const response = await fetch(
                `./creds/network-health/${encodeURIComponent(filename)}/check?skip_proxy=true&reconcile=true`,
                { method: 'POST', headers: getAuthHeaders() }
            );
            const data = await response.json();
            if (response.ok && data.ok) {
                okCount++;
                resultMessages.push(`✅ ${filename}`);
            } else {
                failCount++;
                resultMessages.push(`❌ ${filename}: ${_summarizeCheckFailure(data)}`);
            }
        } catch (error) {
            failCount++;
            resultMessages.push(`❌ ${filename}: ${error.message}`);
        }
    }));
    await AppState.antigravityCreds.refresh();
    const summary = `批量检测完成！\n\n通过: ${okCount} 个\n失败: ${failCount} 个\n总计: ${selectedFiles.length} 个\n\n详细结果:\n${resultMessages.join('\n')}`;
    if (failCount === 0) {
        showStatus(`✅ 批量检测完成：${okCount} 个账号全部通过`, 'success');
        showMessageModal('批量检测完成', summary, 'success');
    } else if (okCount === 0) {
        showStatus(`❌ 批量检测完成：${failCount} 个账号全部失败`, 'error');
        showMessageModal('批量检测完成', summary, 'error');
    } else {
        showStatus(`⚠️ 批量检测完成：通过 ${okCount}/${selectedFiles.length} 个，失败 ${failCount} 个`, 'info');
        showMessageModal('批量检测完成', summary, 'info');
    }
}

function batchSwitchAntigravityProxyGroup() {
    const filenames = Array.from(AppState.antigravityCreds.selectedFiles);
    if (!filenames.length) {
        showStatus('请先选择要切换代理策略的 Antigravity 账号', 'error');
        return;
    }
    return openProxyPolicyDialog({ filenames });
}

function formatFileSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return Math.round(bytes / 1024) + ' KB';
    return Math.round(bytes / (1024 * 1024)) + ' MB';
}

function formatCooldownTime(remainingSeconds) {
    const hours = Math.floor(remainingSeconds / 3600);
    const minutes = Math.floor((remainingSeconds % 3600) / 60);
    const seconds = remainingSeconds % 60;

    if (hours > 0) return `${hours}h ${minutes}m ${seconds}s`;
    if (minutes > 0) return `${minutes}m ${seconds}s`;
    return `${seconds}s`;
}


function getVisibleCredentialErrorCodes(status, modelCooldowns, managerType, nowSeconds = Date.now() / 1000) {
    const errorCodes = Array.isArray(status?.error_codes) ? status.error_codes : [];
    if (managerType !== 'antigravity') return errorCodes;

    const hasActiveCooldown = Object.values(modelCooldowns || {})
        .some(until => Number(until) > nowSeconds);
    return hasActiveCooldown
        ? errorCodes
        : errorCodes.filter(code => Number(code) !== 429);
}

// =====================================================================
// 凭证卡片状态徽章（创建卡片与冷却到期精准更新共用）
// =====================================================================
function quotaWindowSummary(groups) {
    const windows = new Set((groups || []).flatMap(group => (group.buckets || []).map(bucket => bucket.window)));
    const labels = [];
    if (windows.has('weekly')) labels.push('每周');
    if (windows.has('5h')) labels.push('5 小时');
    return labels.length ? '已返回额度窗口：' + labels.join('、') : '';
}

function buildCredentialTierBadge(storedTier, quota) {
    const tier = String(storedTier || 'unknown').toUpperCase();
    const badge = document.createElement('span');
    badge.className = 'status-badge cred-tier-badge';
    badge.style.color = 'white';
    const live = quota?.paid_tier;
    if (live && (live.name || live.id)) {
        const name = live.name || live.id;
        const isFree = live.kind === 'free';
        const isPaid = live.kind === 'paid';
        // Google AI Plus 与免费档共用 name="Antigravity Starter Quota"，短标签按 id 判定。
        const productLabel = {
            'g1-plus-tier': 'PLUS', 'g1-pro-tier': 'PRO',
            'g1-ultra-tier': 'ULTRA', 'helium-tier': 'PRO',
        }[String(live.id || '').toLowerCase()];
        badge.style.backgroundColor = isFree ? '#546e7a' : isPaid ? '#2e7d32' : '#616161';
        badge.textContent = '实时: ' + (isFree ? 'STARTER' : (productLabel || name)) + (isPaid ? '（付费）' : '');
        const kind = isFree ? '基础配额' : isPaid ? '付费订阅' : '未能归类';
        badge.title = [`实时档位：${name}（${kind}）`, live.id, quotaWindowSummary(quota.groups),
            live.snapshot_conflict ? `库内快照 ${tier} 与实时档位不一致` : ''].filter(Boolean).join('；');
    } else {
        badge.style.backgroundColor = {ULTRA: '#ff9800', PLUS: '#1565c0', PRO: '#2e7d32', FREE: '#607d8b'}[tier] || '#9e9e9e';
        badge.textContent = 'Tier: ' + tier;
        badge.title = '凭证等级（库内快照）：' + tier;
    }
    return badge.outerHTML;
}

function buildCredStatusBadges(credInfo, manager) {
    const { status, filename } = credInfo;
    const managerType = manager.type;

    let statusBadges = '';
    statusBadges += status.disabled
        ? '<span class="status-badge disabled">已禁用</span>'
        : '<span class="status-badge enabled">已启用</span>';

    const visibleErrorCodes = getVisibleCredentialErrorCodes(
        status, credInfo.model_cooldowns, managerType
    );
    const holdUntil = Number(credInfo.transient_hold_until || 0);
    const cooling = holdUntil > Date.now() / 1000;
    if (visibleErrorCodes.length > 0) {
        statusBadges += `<span class="error-codes">错误码: ${visibleErrorCodes.join(', ')}</span>`;
        const autoBan = visibleErrorCodes.filter(c => c === 400 || c === 403);
        if (autoBan.length > 0 && status.disabled) {
            statusBadges += '<span class="status-badge" style="background-color: #e74c3c; color: white;">AUTO_BAN</span>';
        }
    } else if (!cooling) {
        statusBadges += '<span class="status-badge" style="background-color: #28a745; color: white;">无错误</span>';
    }

    if (cooling) {
        const end = new Date(holdUntil * 1000).toLocaleTimeString();
        statusBadges += `<span class="status-badge" style="background-color:#b45309;color:white">5xx 账号冷却至 ${escapeHtml(end)}</span>`;
    }

    // Preview状态显示 (仅对geminicli模式显示)
    if (managerType !== 'antigravity' && credInfo.preview !== undefined) {
        if (credInfo.preview) {
            statusBadges += '<span class="status-badge" style="background-color: #28a745; color: white;" title="该凭证支持Preview模型">Preview: ON</span>';
        } else {
            statusBadges += '<span class="status-badge" style="background-color: #8aa5a2; color: white;" title="该凭证不支持Preview模型">Preview: OFF</span>';
        }
    }

    const quota = managerType === 'antigravity' ? AppState.antigravityQuotaOverview.data[filename] : null;
    statusBadges += buildCredentialTierBadge(credInfo.tier, quota);

    // Credit 状态显示（仅 antigravity）
    if (managerType === 'antigravity') {
        if (credInfo.enable_credit) {
            statusBadges += '<span class="status-badge" style="background-color: #2e7d32; color: white;" title="当前已开启Credit模式">Credit: ON</span>';
        } else {
            statusBadges += '<span class="status-badge" style="background-color: #616161; color: white;" title="当前已关闭Credit模式">Credit: OFF</span>';
        }
        statusBadges += `<span class="status-badge proxy-policy-badge" title="配置的并发上限；实际容量仍受请求节奏开关、429 自动收紧和养号限制影响">图片/融合并发: ${Number(credInfo.request_concurrency || 15)} · 图片任务: ${Number(credInfo.image_task_concurrency || 1)}</span>`;
        const proxyLabels = { inherit: '全局代理', custom: '专属代理', direct: '直连' };
        const proxyLabel = credInfo.proxy_mode === 'group'
            ? `代理组: ${proxyGroupName(credInfo.proxy_group_id)}`
            : (proxyLabels[credInfo.proxy_mode || 'inherit'] || '网络策略');
        statusBadges += `<span class="status-badge proxy-policy-badge" title="账号代理策略：${escapeHtml(proxyLabel)}">${escapeHtml(proxyLabel)}</span>`;
        if (credInfo.bound_proxy_node_name) {
            statusBadges += `<span class="status-badge proxy-policy-badge" title="账号当前固定绑定的代理节点">节点: ${escapeHtml(credInfo.bound_proxy_node_name)}</span>`;
        }
        const proxyWarning = credInfo.proxy_502_warning;
        if (proxyWarning?.flagged) {
            statusBadges += `<span class="status-badge" style="background-color: #c62828; color: white;" title="近 ${Number(proxyWarning.window_minutes)} 分钟该账号出现 ${Number(proxyWarning.count)} 次 502（阈值 ${Number(proxyWarning.threshold)}）；建议检测出口或更换节点，502 不一定由代理 IP 引起。">502 频繁 · ${Number(proxyWarning.count)} 次</span>`;
        }
        if (credInfo.egress_ip) {
            const country = credInfo.egress_country ? ` · ${escapeHtml(credInfo.egress_country)}` : '';
            statusBadges += `<span class="status-badge proxy-policy-badge" title="该账号最近检测到的固定出口 IP">IP: ${escapeHtml(credInfo.egress_ip)}${country}</span>`;
        }
        const eligibilityLabels = {
            eligible: ['地区合格', '#2e7d32'],
            geo_blocked: ['地区不可用', '#c62828'],
            account_blocked: ['账号无资格', '#c62828'],
            error: ['检测失败', '#ef6c00'],
            unchecked: ['地区未检测', '#616161']
        };
        const [eligibilityLabel, eligibilityColor] = eligibilityLabels[credInfo.eligibility_status] || eligibilityLabels.unchecked;
        statusBadges += `<span class="status-badge" style="background-color: ${eligibilityColor}; color: white;" title="出口 IP 与 Antigravity 地区资格检测结果">${eligibilityLabel}</span>`;
        // 条款封禁（TOS_VIOLATION）：Google 永久停用该账号，需提交申诉恢复
        if (credInfo.tos_banned) {
            statusBadges += `<span class="status-badge" style="background-color: #b71c1c; color: white;" title="Google 以违反服务条款（TOS_VIOLATION）停用了该账号：已自动禁用并停止参与调度。请通过 Google 申诉链接提交申诉，申诉通过后重新启用即可恢复">账号待申诉</span>`;
        }
        if (credInfo.binding_status === 'proxy_drift' || credInfo.binding_status === 'proxy_failed') {
            const bindTip = credInfo.binding_reason || '绑定代理异常，需要重新检测或重绑';
            statusBadges += `<span class="status-badge" style="background-color: #c62828; color: white;" title="${bindTip}">${credInfo.binding_status === 'proxy_drift' ? 'IP 漂移' : '代理失败'}</span>`;
        } else if (credInfo.binding_status === 'proxy_rebound') {
            // PX6 节点到期后由定时任务自动换了一台；原因里带旧节点与新节点。
            const reboundTip = credInfo.binding_reason || '代理节点已到期，已自动换绑到新节点';
            statusBadges += `<span class="status-badge" style="background-color: #1565c0; color: white;" title="${reboundTip}">已换绑</span>`;
        }
    }

    // 模型级冷却状态
    if (credInfo.model_cooldowns && Object.keys(credInfo.model_cooldowns).length > 0) {
        const currentTime = Date.now() / 1000;
        const activeCooldowns = Object.entries(credInfo.model_cooldowns)
            .filter(([, until]) => until > currentTime)
            .map(([model, until]) => {
                const remaining = Math.max(0, Math.floor(until - currentTime));
                const shortModel = model.replace('gemini-', '').replace('-exp', '')
                    .replace('2.0-', '2-').replace('1.5-', '1.5-');
                return {
                    model: shortModel,
                    time: formatCooldownTime(remaining).replace(/s$/, '').replace(/ /g, ''),
                    fullModel: model
                };
            });

        if (activeCooldowns.length > 0) {
            activeCooldowns.slice(0, 2).forEach(item => {
                statusBadges += `<span class="cooldown-badge" data-manager="${managerType}" data-model="${item.fullModel}" style="background-color: #17a2b8;" title="模型: ${item.fullModel}">⏰ ${item.model}: ${item.time}</span>`;
            });
            if (activeCooldowns.length > 2) {
                const remaining = activeCooldowns.length - 2;
                const remainingModels = activeCooldowns.slice(2).map(i => `${i.fullModel}: ${i.time}`).join('\n');
                statusBadges += `<span class="cooldown-badge" style="background-color: #17a2b8;" title="其他模型:\n${remainingModels}">+${remaining}</span>`;
            }
        }
    }

    return statusBadges;
}

// =====================================================================
// 凭证卡片创建（通用）
// =====================================================================
function renderAntigravityAccountUsage(snapshot) {
    if (!snapshot) return '';
    const modeLabel = { custom: '账号自定义', off: '单独关闭' }[snapshot.mode];
    return `
        <div class="cred-account-usage">
            <strong>账号用量</strong>
            <div class="cred-account-usage-content" aria-live="polite">
                ${renderAntigravityAccountUsageDetails(snapshot)}
            </div>
            ${modeLabel ? `<span class="cred-account-usage-mode">${modeLabel}</span>` : ''}
        </div>`;
}

function renderAntigravityAccountUsageDetails(snapshot) {
    if (!snapshot.windows) {
        return {
            disabled: '全局已关闭',
            unconfigured: '未设上限',
        }[snapshot.state] ?? '用量暂不可用';
    }

    const format = new Intl.NumberFormat('zh-CN');
    const renderMetric = ({ used, limit }, unit) => {
        const reached = limit > 0 && used >= limit;
        const amount = limit > 0 ? `${format.format(used)}/${format.format(limit)}` : format.format(used);
        return `<span class="${reached ? 'is-at-limit' : ''}">${amount} ${unit}${reached ? ' · 已达限' : ''}</span>`;
    };
    const time = new Date(snapshot.as_of * 1000).toLocaleTimeString('zh-CN', { hour12: false });
    return snapshot.windows.map(window => `
        <span class="cred-account-usage-window" title="实发请求与已确认生成 Token（已用/上限） · 更新于 ${time}">
            <span>近 ${window.seconds === 60 ? '1 分钟' : '1 小时'}</span>
            <span class="cred-account-usage-values">
                ${renderMetric(window.requests, '次')}
                <span class="cred-account-usage-dot" aria-hidden="true">·</span>
                ${renderMetric(window.generated_tokens, 'Token')}
            </span>
        </span>`).join('');
}

function createCredCard(credInfo, manager) {
    const div = document.createElement('div');
    const { status, filename } = credInfo;
    const managerType = manager.type;

    // 卡片样式
    div.className = status.disabled ? 'cred-card disabled' : 'cred-card';

    // 状态徽章
    div.dataset.storedTier = credInfo.tier || '';
    const statusBadges = buildCredStatusBadges(credInfo, manager);
    const warmupBadge = managerType === 'antigravity'
        ? buildAntigravityWarmupBadge(AppState.antigravityWarmup.accounts[filename])
        : '';

    // 路径ID
    const pathId = (managerType === 'antigravity' ? 'ag_' : '') + btoa(encodeURIComponent(filename)).replace(/[+/=]/g, '_');

    // 操作按钮
    const actionButtons = `
        ${status.disabled
            ? `<button class="cred-btn enable" data-filename="${filename}" data-action="enable">启用</button>`
            : `<button class="cred-btn disable" data-filename="${filename}" data-action="disable">禁用</button>`
        }
        <button class="cred-btn view" onclick="toggle${managerType === 'antigravity' ? 'Antigravity' : ''}CredDetails('${pathId}')">查看内容</button>
        <button class="cred-btn download" onclick="download${managerType === 'antigravity' ? 'Antigravity' : ''}Cred('${filename}')">下载</button>
        <button class="cred-btn email" onclick="fetch${managerType === 'antigravity' ? 'Antigravity' : ''}UserEmail('${filename}')">查看账号邮箱</button>
        ${managerType === 'antigravity' ? `<button class="cred-btn" onclick="toggleAntigravityQuotaDetails('${pathId}')" title="查看该凭证的额度信息">查看额度</button>` : ''}
        ${managerType === 'antigravity' ? `<button class="cred-btn" onclick="configureAntigravityNetwork('${filename}')" title="设置全局、直连、专属代理或代理组">网络策略</button>` : ''}
        ${managerType === 'antigravity' ? `<button class="cred-btn" onclick="checkAntigravityNetworkHealth('${filename}')" title="使用账号绑定代理检测出口 IP 与地区资格">检测出口</button>` : ''}
        ${managerType === 'antigravity' ? `<button class="cred-btn" data-prompt-fusion-account="${escapeHtml(filename)}">提示词融合</button>` : ''}
        ${managerType === 'antigravity' ? `<button class="cred-btn" data-concurrency-account="${escapeHtml(filename)}">并发设置</button>` : ''}
        ${managerType === 'antigravity' ? `<button class="cred-btn" data-telemetry-account="${escapeHtml(filename)}">遥测设置</button>` : ''}
        ${managerType === 'antigravity' ? `<button class="cred-btn" data-warmup-account="${escapeHtml(filename)}" title="配置真实业务流量渐进放量">养号</button>` : ''}
        ${managerType === 'antigravity' && credInfo.proxy_mode === 'group' ? `<button class="cred-btn" onclick="checkAntigravityNetworkHealth('${filename}', true)" title="从同组选择其他可用节点并检测出口；独占组保持一账号一节点，无备用节点时保留原绑定">更换节点</button>` : ''}
        ${managerType === 'antigravity' ? (credInfo.enable_credit
            ? `<button class="cred-btn" data-filename="${filename}" data-action="disable_credit" title="关闭该凭证的Credit模式">关闭 Credit</button>`
            : `<button class="cred-btn" data-filename="${filename}" data-action="enable_credit" title="开启该凭证的Credit模式">开启 Credit</button>`
        ) : ''}
        ${managerType !== 'antigravity' ? `<button class="cred-btn" onclick="configurePreviewChannel('${filename}')" title="配置Preview通道，启用实验性功能">设置预览</button>` : ''}
        <button class="cred-btn" onclick="verify${managerType === 'antigravity' ? 'Antigravity' : ''}ProjectId('${filename}')" title="重新获取Project ID，可恢复403错误">检验</button>
        <button class="cred-btn" onclick="test${managerType === 'antigravity' ? 'Antigravity' : ''}Credential('${filename}')" title="测试凭证是否可用">消息测试</button>
        <button class="cred-btn" onclick="toggle${managerType === 'antigravity' ? 'Antigravity' : ''}ErrorDetails('${pathId}')" title="查看该凭证的详细报错信息">查看报错</button>
        <button class="cred-btn delete" data-filename="${filename}" data-action="delete">删除</button>
        ${managerType === 'antigravity' ? '<button type="button" class="cred-btn" data-adjust-account-usage>调整用量</button>' : ''}
    `;

    // 邮箱信息
    const emailInfo = credInfo.user_email
        ? `<div class="cred-email" style="font-size: 12px; color: #666; margin-top: 2px;">${credInfo.user_email}</div>`
        : '<div class="cred-email" style="font-size: 12px; color: #999; margin-top: 2px; font-style: italic;">未获取邮箱</div>';

    const checkboxClass = manager.getElementId('file-checkbox');

    div.innerHTML = `
        <div class="cred-header">
            <div style="display: flex; align-items: center; gap: 10px;">
                <input type="checkbox" class="${checkboxClass}" data-filename="${filename}" onchange="toggle${managerType === 'antigravity' ? 'Antigravity' : ''}FileSelection('${filename}')">
                <div>
                    <div class="cred-filename">${filename}</div>
                    ${emailInfo}
                </div>
            </div>
            <div class="cred-status">${statusBadges}${warmupBadge}</div>
        </div>
        ${managerType === 'antigravity' ? renderAntigravityAccountUsage(credInfo.account_usage) : ''}
        <div class="cred-actions">${actionButtons}</div>
        ${managerType === 'antigravity' ? `<div class="cred-tier-notice">${buildAntigravityTierSnapshotNotice(filename)}</div>` + buildAntigravityQuotaOverviewInline(filename) : ''}
        <div class="cred-details" id="details-${pathId}">
            <div class="cred-content" data-filename="${filename}" data-loaded="false">点击"查看内容"按钮加载文件详情...</div>
        </div>
        <div class="cred-details" id="errors-${pathId}">
            <div class="cred-content" data-filename="${filename}" data-loaded="false" style="background-color: #fff3cd; border-color: #ffc107;">点击"查看报错"按钮加载报错信息...</div>
        </div>
        ${managerType === 'antigravity' ? `
        <div class="cred-quota-details" id="quota-${pathId}" style="display: none;">
            <div class="cred-quota-content" data-filename="${filename}" data-loaded="false">
                点击"查看额度"按钮加载额度信息...
            </div>
        </div>
        ` : ''}
    `;

    // 添加事件监听
    div.querySelectorAll('[data-filename][data-action]').forEach(button => {
        button.addEventListener('click', function () {
            const fn = this.getAttribute('data-filename');
            const action = this.getAttribute('data-action');
            if (action === 'delete') {
                if (confirm(`确定要删除${managerType === 'antigravity' ? ' Antigravity ' : ''}凭证文件吗？\n${fn}`)) {
                    manager.action(fn, action);
                }
            } else {
                manager.action(fn, action);
            }
        });
    });
    div.querySelectorAll('[data-concurrency-account]').forEach(button => {
        button.addEventListener('click', () => openAccountConcurrencyDialog(button.dataset.concurrencyAccount));
    });
    div.querySelector('[data-adjust-account-usage]')?.addEventListener('click', () => openAccountUsageDialog(div, credInfo));
    div.querySelectorAll('[data-telemetry-account]').forEach(button => {
        button.addEventListener('click', () => openAccountTelemetryDialog(button.dataset.telemetryAccount));
    });
    div.querySelectorAll('[data-prompt-fusion-account]').forEach(button => {
        button.addEventListener('click', () => openAccountPromptFusion(button.dataset.promptFusionAccount));
    });
    div.querySelectorAll('[data-warmup-account]').forEach(button => {
        button.addEventListener('click', () => {
            openAntigravityWarmupDialog(button.dataset.warmupAccount);
        });
    });

    return div;
}

async function openAccountTelemetryDialog(filename) {
    document.getElementById('accountTelemetryDialog')?.remove();
    const dialog = document.createElement('dialog');
    dialog.id = 'accountTelemetryDialog';
    dialog.className = 'proxy-policy-dialog telemetry-settings-dialog';
    dialog.setAttribute('aria-labelledby', 'accountTelemetryTitle');
    dialog.innerHTML = `<form class="proxy-policy-form">
        <div class="proxy-dialog-head"><h3 id="accountTelemetryTitle">账号遥测</h3><button type="button" data-close class="proxy-dialog-close" aria-label="关闭">×</button></div>
        <p class="telemetry-account">${escapeHtml(filename)}</p>
        <label class="proxy-dialog-field"><span>遥测模式</span><select name="mode" disabled><option value="off">关闭</option><option value="preview">仅本地预览</option><option value="send">发送至 Google（已下线）</option></select></label>
        <p class="telemetry-help">独立绑定此账号的身份与环境，不影响其他账号。</p>
        <div class="telemetry-notice"><strong>仅记录真实请求元数据</strong><span>包含模型、用量、耗时和会话标识，不含提示词和回答。对外发送已下线，默认只做本地预览；该能力属实验性质，不建议生产开启。不修改账号的数据分享偏好。</span></div>
        <div data-status class="telemetry-status" aria-live="polite">正在加载…</div>
        <p data-error role="alert" class="proxy-dialog-copy"></p>
        <div class="proxy-dialog-actions"><button type="button" data-refresh class="secondary">刷新状态</button><button type="button" data-close class="secondary">取消</button><button type="submit" disabled>保存</button></div>
    </form>`;
    const form = dialog.querySelector('form');
    const save = form.querySelector('[type="submit"]');
    const errorLabel = dialog.querySelector('[data-error]');
    const statusLabel = dialog.querySelector('[data-status]');
    const endpoint = `./creds/${encodeURIComponent(filename)}/telemetry?mode=antigravity`;
    let identityRetryTimer;
    const display = (data, preserveMode = false) => {
        if (!preserveMode) form.elements.mode.value = data.mode;
        const sendOption = form.elements.mode.querySelector('option[value="send"]');
        if (sendOption) {
            const allowed = data.send_enabled === true;
            // 已下线的发送选项不可选；当前账号仍是 send 时保留可见，便于切回预览。
            sendOption.disabled = !allowed && form.elements.mode.value !== 'send';
            sendOption.textContent = allowed ? '发送至 Google（实验）' : '发送至 Google（已下线）';
        }
        clearTimeout(identityRetryTimer);
        if (!data.identity_ready && dialog.open) {
            identityRetryTimer = setTimeout(() => load(true), Math.max(1, data.identity_retry_seconds || 60) * 1000);
        }
        statusLabel.innerHTML = _telemetryFacts([
            ['账号身份', data.identity_ready ? '已获取 · 自动缓存' : `自动获取暂未成功 · ${data.identity_retry_seconds || 60} 秒后重试`],
            ['环境绑定', data.environment_matches ? '一致 · 自动同步' : '等待可用账号出口'],
            ['等待发送', `${data.queue_depth ?? 0} / ${data.queue_capacity ?? 256} 条`],
            ['最近处理', `${CM_TELEMETRY_LABELS[data.last_outcome] || '暂无事件'}${data.last_http_status ? ` · HTTP ${data.last_http_status}` : ''}`],
            ['处理时间', data.last_event_at ? new Date(data.last_event_at * 1000).toLocaleString() : '—'],
            ['安装标识', data.installation_id || '保存后建立', true]
        ]);
    };
    const load = async (preserveMode = false) => {
        try {
            errorLabel.textContent = '';
            const response = await fetch(endpoint, { headers: getAuthHeaders() });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '加载失败');
            display(data, preserveMode);
            form.elements.mode.disabled = false;
            save.disabled = false;
        } catch (error) { errorLabel.textContent = error.message; }
    };
    dialog.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => dialog.close()));
    dialog.querySelector('[data-refresh]').addEventListener('click', () => load());
    dialog.addEventListener('close', () => { clearTimeout(identityRetryTimer); dialog.remove(); });
    form.addEventListener('submit', async event => {
        event.preventDefault();
        save.disabled = true;
        errorLabel.textContent = '';
        try {
            const response = await fetch(endpoint, { method: 'PATCH', headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' }, body: JSON.stringify({ mode: form.elements.mode.value }) });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '保存失败');
            display(data);
        } catch (error) { errorLabel.textContent = error.message; }
        finally { save.disabled = false; }
    });
    document.body.appendChild(dialog);
    dialog.showModal();
    await load();
}

function openAccountConcurrencyDialog(filename) {
    const current = AppState.antigravityCreds.data[filename] || {};
    document.getElementById('accountConcurrencyDialog')?.remove();
    const dialog = document.createElement('dialog');
    dialog.id = 'accountConcurrencyDialog';
    dialog.className = 'proxy-policy-dialog';
    dialog.setAttribute('aria-labelledby', 'accountConcurrencyTitle');
    dialog.innerHTML = `<form class="proxy-policy-form">
        <div class="proxy-dialog-head"><h3 id="accountConcurrencyTitle">账号并发设置</h3><button type="button" data-close class="proxy-dialog-close" aria-label="关闭">×</button></div>
        <p class="proxy-dialog-copy">${escapeHtml(current.user_email || filename)}</p>
        <label class="proxy-dialog-field"><span>图片和提示词融合的单账号并发上限</span><input name="requestConcurrency" type="number" min="1" max="64" step="1" placeholder="留空跟随全局，当前 ${Number(current.request_concurrency || 15)}"></label>
        <label class="proxy-dialog-field"><span>同时执行的图片任务数</span><input name="imageTaskConcurrency" type="number" min="1" max="64" step="1" required></label>
        <p class="proxy-dialog-copy">两项均支持 1–64。图片任务包含完整生成过程；图片与提示词融合请求共用单账号在飞上限。普通文本请求按可用账号轮转。在飞上限在请求节奏控制开启时生效，429 自动收紧及养号限制继续生效。下调不会中断正在执行的任务，后续任务等待空位。</p>
        <p data-error role="alert" class="proxy-dialog-copy"></p>
        <div class="proxy-dialog-actions"><button type="button" data-close class="secondary">取消</button><button type="submit">保存并实时生效</button></div>
    </form>`;
    const form = dialog.querySelector('form');
    form.elements.requestConcurrency.value = current.request_concurrency_override ?? '';
    form.elements.imageTaskConcurrency.value = current.image_task_concurrency ?? 1;
    dialog.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => dialog.close()));
    dialog.addEventListener('close', () => dialog.remove());
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (!form.reportValidity()) return;
        const save = form.querySelector('[type="submit"]');
        const errorLabel = dialog.querySelector('[data-error]');
        save.disabled = true;
        errorLabel.textContent = '';
        try {
            const response = await fetch(`./creds/${encodeURIComponent(filename)}/concurrency?mode=antigravity`, {
                method: 'PATCH', headers: getAuthHeaders(),
                body: JSON.stringify({
                    request_concurrency: form.elements.requestConcurrency.value === '' ? null : Number(form.elements.requestConcurrency.value),
                    image_task_concurrency: Number(form.elements.imageTaskConcurrency.value)
                })
            });
            const data = await response.json();
            if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '并发设置保存失败，请检查输入');
            dialog.close();
            showStatus(data.message, 'success');
            await AppState.antigravityCreds.refresh();
        } catch (error) {
            errorLabel.textContent = error.message;
        } finally {
            save.disabled = false;
        }
    });
    document.body.appendChild(dialog);
    dialog.showModal();
    form.elements.requestConcurrency.focus();
}

const accountUsageEditorFields = {
    requests_per_minute: '每分钟请求次数',
    requests_per_hour: '每小时请求次数',
    generated_tokens_per_minute: '每分钟生成 Token',
    generated_tokens_per_hour: '每小时生成 Token',
};

async function openAccountUsageDialog(card, credInfo) {
    if (document.getElementById('accountUsageDialog')) return;
    const dialog = document.createElement('dialog');
    dialog.id = 'accountUsageDialog';
    dialog.className = 'proxy-policy-dialog';
    dialog.setAttribute('aria-labelledby', 'accountUsageDialogTitle');
    dialog.setAttribute('aria-describedby', 'accountUsageDialogHint');
    dialog.innerHTML = `<form class="proxy-policy-form">
        <div class="proxy-dialog-head"><h3 id="accountUsageDialogTitle">调整用量</h3><button type="button" data-close class="proxy-dialog-close" aria-label="关闭">×</button></div>
        <p class="proxy-dialog-copy account-usage-dialog-account" data-account></p>
        <p id="accountUsageDialogHint" class="proxy-dialog-copy">账号值优先，留空继承全局，填 0 表示该项不限。</p>
        <fieldset class="account-usage-dialog-fields" aria-label="账号用量上限" disabled>
            ${Object.entries(accountUsageEditorFields).map(([name, label]) => `<label class="proxy-dialog-field">
                <span>${label}</span><input name="${name}" type="number" min="0" max="${Number.MAX_SAFE_INTEGER}" step="1" inputmode="numeric">
            </label>`).join('')}
        </fieldset>
        <label class="account-usage-dialog-off"><input name="off" type="checkbox" disabled> 单独关闭此账号的用量限制</label>
        <p class="proxy-dialog-copy" data-loading role="status">正在加载账号用量设置…</p>
        <p class="proxy-dialog-copy" data-error role="alert" hidden></p>
        <div class="proxy-dialog-actions">
            <button type="button" data-inherit class="secondary" disabled>恢复继承</button>
            <button type="button" data-close class="secondary">取消</button>
            <button type="submit" disabled>保存</button>
        </div>
    </form>`;
    dialog.querySelector('[data-account]').textContent = credInfo.user_email || credInfo.filename;
    const form = dialog.querySelector('form');
    const fields = form.querySelector('fieldset');
    const off = form.elements.off;
    const reset = form.querySelector('[data-inherit]');
    const save = form.querySelector('[type="submit"]');
    const loading = dialog.querySelector('[data-loading]');
    const errorLabel = dialog.querySelector('[data-error]');
    const closeButtons = dialog.querySelectorAll('[data-close]');
    const inputs = Object.keys(accountUsageEditorFields).map(name => form.elements[name]);
    const endpoint = `./creds/${encodeURIComponent(credInfo.filename)}/usage-policy`;
    const controller = new AbortController();
    let loaded = false;
    let saving = false;

    function updateControls() {
        off.disabled = reset.disabled = save.disabled = !loaded || saving;
        fields.disabled = off.disabled || off.checked;
        closeButtons.forEach(button => { button.disabled = saving; });
    }
    function showError(message) {
        errorLabel.textContent = message;
        errorLabel.hidden = !message;
    }

    off.addEventListener('change', updateControls);
    reset.addEventListener('click', () => {
        off.checked = false;
        inputs.forEach(input => { input.value = ''; });
        updateControls();
        inputs[0].focus();
    });
    closeButtons.forEach(button => button.addEventListener('click', () => dialog.close()));
    dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
    dialog.addEventListener('close', () => {
        controller.abort();
        dialog.remove();
    });
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (!loaded || saving || !form.reportValidity()) return;
        const limits = Object.fromEntries(inputs.filter(input => input.value !== '').map(input => [input.name, input.valueAsNumber]));
        const payload = off.checked ? { mode: 'off' } : Object.keys(limits).length ? { mode: 'custom', limits } : { mode: 'inherit' };
        saving = true;
        updateControls();
        showError('');
        try {
            const response = await fetch(endpoint, {
                method: 'PATCH',
                headers: getAuthHeaders(),
                body: JSON.stringify(payload),
            });
            const data = await readJsonResponse(response, '账号用量设置保存失败');
            credInfo.account_usage = data.account_usage;
            const usageRow = card.querySelector('.cred-account-usage');
            const usageHtml = renderAntigravityAccountUsage(data.account_usage);
            if (usageRow) usageRow.outerHTML = usageHtml;
            else card.querySelector('.cred-actions')?.insertAdjacentHTML('beforebegin', usageHtml);
            dialog.close();
            showStatus('账号用量设置已保存', 'success');
        } catch (error) {
            showError(error.message);
        } finally {
            saving = false;
            updateControls();
        }
    });

    document.body.appendChild(dialog);
    dialog.showModal();
    try {
        const response = await fetch(endpoint, { headers: getAuthHeaders(), signal: controller.signal });
        const data = await readJsonResponse(response, '账号用量设置加载失败');
        if (!dialog.open) return;
        const { mode, overrides, global_limits: globalLimits } = data.account_usage;
        const format = new Intl.NumberFormat('zh-CN');
        inputs.forEach(input => {
            input.value = overrides[input.name] ?? '';
            const globalValue = globalLimits[input.name];
            input.placeholder = !globalLimits.enabled ? '全局未启用'
                : (globalValue === 0 ? '全局不限' : `全局 ${format.format(globalValue)}`);
        });
        off.checked = mode === 'off';
        loaded = true;
        updateControls();
        if (document.activeElement === closeButtons[0]) (off.checked ? off : inputs[0]).focus();
    } catch (error) {
        if (dialog.open) showError(error.message);
    } finally {
        loading.hidden = true;
    }
}

const ANTIGRAVITY_WARMUP_CONFIG_FIELDS = [
    ['account_initial_concurrency', '账号初始并发'],
    ['account_target_concurrency', '账号目标并发（0=跟随现有配置）'],
    ['account_initial_interval_ms', '账号初始发起间隔（ms）'],
    ['account_target_interval_ms', '账号目标发起间隔（ms）'],
    ['ip_initial_concurrency', 'IP 组初始并发'],
    ['ip_target_concurrency', 'IP 组目标并发'],
    ['ip_initial_interval_ms', 'IP 组初始发起间隔（ms）'],
    ['ip_target_interval_ms', 'IP 组目标发起间隔（ms）'],
    ['success_threshold', '每档真实成功请求数'],
    ['window_seconds', '每档最短观察时间（秒）'],
    ['max_level', '最大渐进档位'],
    ['hourly_cap', '新号每小时请求上限（0=不限）'],
    ['ramp_hours', '新号限速持续小时数（到点自动解除）'],
];

function buildAntigravityWarmupBadge(state) {
    if (!state || state.status === 'off') return '';
    const labels = {
        warming: '养号中',
        paused: '养号已暂停',
        cancelled: '已取消养号',
        active: '养号完成',
        account_forbidden: 'TOS 永久退出',
    };
    const level = Number(state.level || 0) + 1;
    const maxLevel = Number(state.config?.max_level || 3) + 1;
    const label = labels[state.status] || state.status;
    const progress = `档位 ${level}/${maxLevel}，本档成功 ${Number(state.success_count || 0)}`;
    return `<span class="status-badge proxy-policy-badge" title="${progress}">${label}</span>`;
}

function buildAntigravityWarmupConfigFields(config, prefix, fields = ANTIGRAVITY_WARMUP_CONFIG_FIELDS) {
    return fields.map(([key, label]) => `
        <div class="proxy-dialog-field">
            <label for="${prefix}${key}">${label}</label>
            <input type="number" id="${prefix}${key}" data-warmup-key="${key}"
                value="${Number(config[key] ?? 0)}" min="0" step="1" style="width: 100%;">
        </div>
    `).join('');
}

function readAntigravityWarmupConfigFields(container) {
    const config = {};
    container.querySelectorAll('[data-warmup-key]').forEach(input => {
        config[input.dataset.warmupKey] = Number.parseInt(input.value, 10);
    });
    return config;
}

const ANTIGRAVITY_WARMUP_STATUS_LABELS = {
    off: '未开启', warming: '养号中', paused: '已暂停',
    active: '已完成', cancelled: '已取消', account_forbidden: '已退出（TOS）',
};

function formatWarmupDuration(seconds) {
    const value = Math.max(Number(seconds) || 0, 0);
    if (value >= 3600 && value % 3600 === 0) return `${value / 3600} 小时`;
    if (value >= 60 && value % 60 === 0) return `${value / 60} 分钟`;
    return `${Number(value.toFixed(3))} 秒`;
}

function formatWarmupDwell(seconds) {
    const total = Math.max(0, Math.floor(Number(seconds) || 0));
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    if (hours) return `${hours} 小时 ${minutes} 分`;
    if (minutes) return `${minutes} 分`;
    return `${total} 秒`;
}

function formatWarmupEta(epochSeconds) {
    const d = new Date(Number(epochSeconds) * 1000);
    const p = n => String(n).padStart(2, '0');
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function renderAntigravityWarmupAccounts() {
    const container = document.getElementById('antigravityWarmupAccounts');
    const summary = document.getElementById('antigravityWarmupSummary');
    if (!container || !summary) return;
    const accounts = Object.values(AppState.antigravityWarmup.accounts);
    const count = status => accounts.filter(state => state.status === status).length;
    // 汇总行即筛选项：点哪一项就只看这一类，再点一次回到「养号中」。
    const filter = AppState.antigravityWarmup.filter || 'warming';
    // 养号中的排序权重；「全部」只统计有养号状态的账号，不是整池账号数。
    const order = { warming: 0, paused: 1, active: 2, account_forbidden: 3 };
    const tracked = accounts.filter(state => Object.hasOwn(order, state.status));
    const chips = [
        ['warming', '养号中'],
        ['paused', '已暂停'],
        ['active', '已完成'],
        ['account_forbidden', '已退出'],
        ['all', '全部'],
    ];
    summary.innerHTML = chips.map(([key, label]) => {
        const value = key === 'all' ? tracked.length : count(key);
        const active = key === filter ? ' is-active' : '';
        return `<button type="button" class="warmup-chip${active}" data-warmup-filter="${key}" `
            + `aria-pressed="${key === filter}">${label} <b>${value}</b> 个</button>`;
    }).join('');
    summary.querySelectorAll('[data-warmup-filter]').forEach(button => {
        button.addEventListener('click', () => {
            const next = button.dataset.warmupFilter;
            AppState.antigravityWarmup.filter = next === 'warming' ? 'warming' : next;
            renderAntigravityWarmupAccounts();
        });
    });

    // 养号中优先，其次暂停、已完成、已退出；同状态按文件名稳定排序。
    const visible = accounts
        .filter(state => {
            if (filter === 'all') return Object.hasOwn(order, state.status);
            return state.status === filter;
        })
        .sort((a, b) => (order[a.status] ?? 9) - (order[b.status] ?? 9)
            || String(a.credential_name).localeCompare(String(b.credential_name)));
    if (!visible.length) {
        container.innerHTML = `<p class="warmup-empty">${filter === 'warming' ? '暂无正在养号的账号。' : '该类账号暂无记录。'}</p>`;
        return;
    }
    container.innerHTML = `<table class="warmup-table">
        <thead><tr><th scope="col">账号</th><th scope="col">当前限制</th><th scope="col">养号目标</th><th scope="col">进度</th><th scope="col">操作</th></tr></thead>
        <tbody>${visible.map(state => {
            const config = state.config || {};
            const limits = state.limits || {};
            const filename = state.credential_name;
            const name = state.user_email || filename;
            const targetConcurrency = state.target_limits?.account_concurrency
                ?? (config.account_target_concurrency || '跟随全局');
            const targetInterval = state.target_limits?.account_interval
                ?? Number(config.account_target_interval_ms || 0) / 1000;
            const maxLevel = Number(config.max_level || 3);
            const level = Number(state.level || 0);
            const elapsed = state.window_started_at
                ? Math.max(Math.floor(Date.now() / 1000 - Number(state.window_started_at)), 0) : 0;
            const window = Number(config.window_seconds || 0);
            // 养号已改为「驻留时长 × 本档成功」双门控，进度文案跟随后端返回的 stage。
            const stage = state.stage || {};
            const needSuccess = Number(stage.need_success || 20);
            const needHours = Math.round(Number(stage.need_hours || 24));
            const dwell = stage.dwell_seconds;
            const progress = level >= maxLevel ? '已达养号目标'
                : `本档成功 ${Number(state.success_count || 0)} / ${needSuccess}`;
            let observation = level >= maxLevel ? '达标后自动恢复普通调度'
                : dwell == null ? `需坐满 ${needHours} 小时`
                : `已驻留 ${formatWarmupDwell(dwell)} / ${needHours} 小时`;
            const eta = level >= maxLevel ? ''
                : stage.eta_full_at ? `预计 ${formatWarmupEta(stage.eta_full_at)} 满档` : '';
            if (state.status === 'paused') observation = '养号已暂停';
            if (state.status === 'account_forbidden') observation = '已永久退出养号';
            return `<tr>
                <td class="warmup-account"><strong>${escapeHtml(name)}</strong>
                    ${name !== filename ? `<small>${escapeHtml(filename)}</small>` : ''}
                    <span class="warmup-state ${state.status === 'warming' ? 'is-warming' : 'is-stopped'}">${ANTIGRAVITY_WARMUP_STATUS_LABELS[state.status]}</span></td>
                <td data-label="当前限制">并发 ${Number(limits.account_concurrency || 1)}<small>间隔 ${formatWarmupDuration(limits.account_interval)}</small></td>
                <td data-label="养号目标">并发 ${escapeHtml(String(targetConcurrency))}<small>间隔 ${formatWarmupDuration(targetInterval)}</small></td>
                <td class="warmup-progress" data-label="进度">第 ${level + 1} / ${maxLevel + 1} 档<small>${progress}</small><small>${observation}</small>${eta ? `<small>${eta}</small>` : ''}</td>
                <td class="warmup-row-actions">
                    <button type="button" class="warmup-button" data-warmup-manage="${encodeURIComponent(filename)}" aria-label="管理 ${escapeHtml(name)} 的养号">管理</button>
                </td>
            </tr>`;
        }).join('')}</tbody>
    </table>`;
    container.querySelectorAll('[data-warmup-manage]').forEach(button => {
        button.addEventListener('click', () => openAntigravityWarmupDialog(decodeURIComponent(button.dataset.warmupManage)));
    });
}

/* 「养号后多久封号」：导入 → 首次 403 的时长分布。
 * 一张图两组颜色：每个档位一根柱子，柱长 = 该档封号数，柱内按数量切成
 * 蓝（养过号）/ 灰（没养号）两段。分桶（含 7 / 14 / 30 天边界）由后端
 * /antigravity/warmup 下发，前端只渲染，避免同一口径在前后端各写一份。 */
function formatBanAgeParts(seconds) {
    const value = Math.max(Number(seconds) || 0, 0);
    const asDays = value >= 86400;
    const raw = asDays ? value / 86400 : value / 3600;
    const text = raw >= 10 ? Math.round(raw) : Math.round(raw * 10) / 10;
    return { value: String(text), unit: asDays ? '天' : '小时' };
}

function formatBanAgeSpan(seconds) {
    const parts = formatBanAgeParts(seconds);
    return `${parts.value} ${parts.unit}`;
}

function renderAntigravityWarmupBanAge() {
    const card = document.getElementById('antigravityWarmupBanAge');
    const host = document.getElementById('antigravityWarmupBanAgeBars');
    if (!card || !host) return;
    const banAge = AppState.antigravityWarmup.ban_age || {};
    const buckets = Array.isArray(banAge.buckets) ? banAge.buckets : [];
    const known = Number(banAge.known || 0);
    const missing = Number(banAge.missing || 0);
    if (!buckets.length || (!known && !missing)) {
        card.hidden = true;
        return;
    }
    const groups = banAge.groups || {};
    const warmed = groups.warmed || {};
    const never = groups.never || {};

    // 头部徽章：样本量 + 缺字段量，让「这张图能信到什么程度」写在脸上。
    const meta = document.getElementById('antigravityWarmupBanAgeMeta');
    if (meta) {
        meta.textContent = missing
            ? `样本 ${known} · 缺首次 403 ${missing}`
            : `样本 ${known}`;
    }

    // 两张中位对比卡：养号到底把寿命推后了多少，先给结论再看分布。
    const stats = document.getElementById('antigravityWarmupBanAgeStats');
    if (stats) {
        const statCard = (cls, label, group) => {
            const count = Number(group.known || 0);
            const median = group.median_seconds == null ? null : formatBanAgeParts(group.median_seconds);
            return `<div class="warmup-banage-stat">
                <span class="k"><i class="is-${cls}"></i>${label}</span>
                <span class="v">${median ? median.value : '—'}${median ? `<small>${median.unit}</small>` : ''}</span>
                <span class="n">${count ? `中位 · ${count} 个被封` : '暂无样本'}</span>
            </div>`;
        };
        stats.innerHTML = statCard('warmed', '养过号', warmed) + statCard('never', '没养号', never);
    }

    // 每档一根柱：长度 = 该档封号数（按各档最大值缩放），段长 = 两组数量。
    const max = Math.max(1, ...buckets.map(bucket => Number(bucket.count || 0)));
    host.innerHTML = buckets.map(bucket => {
        const warmedCount = Number(bucket.warmed || 0);
        const neverCount = Number(bucket.never || 0);
        const total = warmedCount + neverCount;
        const warmedWidth = Math.round(warmedCount / max * 100);
        const neverWidth = Math.round(neverCount / max * 100);
        const share = total ? Math.round(warmedCount / total * 100) : 0;
        const empty = total ? '' : ' is-empty';
        return `<div class="warmup-banage-row${empty}">
            <span class="warmup-banage-label">${escapeHtml(bucket.label)}</span>
            <span class="warmup-banage-track" title="该档 ${total} 个：养过号 ${warmedCount} 个（${share}%）/ 没养号 ${neverCount} 个">
                ${warmedWidth ? `<i class="is-warmed" style="width:${warmedWidth}%"></i>` : ''}
                ${neverWidth ? `<i class="is-never" style="width:${neverWidth}%"></i>` : ''}
            </span>
            <span class="warmup-banage-counts">
                <b class="is-warmed${warmedCount ? '' : ' is-zero'}">${warmedCount}</b>
                <b class="is-never${neverCount ? '' : ' is-zero'}">${neverCount}</b>
            </span>
        </div>`;
    }).join('');

    const note = document.getElementById('antigravityWarmupBanAgeNote');
    if (note) {
        const lines = ['口径：账号导入时间 → 首次 403 时刻；已复检解禁的号仍计入。'];
        if (missing) {
            const warmedMissing = Number(banAge.missing_warmed || 0);
            lines.push(`另有 ${missing} 个 403 历史账号缺「首次 403」时刻未计入`
                + (warmedMissing ? `（其中养过号 ${warmedMissing} 个）` : '') + '。');
        }
        if (known && Number(never.known || 0)) {
            lines.push('两组不是随机对照：早期导入的号多数没走养号，读差异时留意批次。');
        }
        note.innerHTML = lines.map(line => `<span>${escapeHtml(line)}</span>`).join('');
    }
    card.hidden = false;
}

async function loadAntigravityWarmupOverview(showErrors = true) {
    const errorMessage = document.getElementById('antigravityWarmupError');
    try {
        const response = await fetch('./antigravity/warmup', { headers: getAuthHeaders() });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '加载养号状态失败');
        AppState.antigravityWarmup = {
            accounts: data.accounts || {},
            ip_groups: data.ip_groups || {},
            defaults: data.defaults || {},
            ladder: data.ladder || {},
            // 「养号后多久封号」分布随看板一起下发；缺字段时保留上一次结果。
            ban_age: data.ban_age || AppState.antigravityWarmup.ban_age || null,
            // 刷新时保留用户选中的筛选项，避免每次都回到「养号中」。
            filter: AppState.antigravityWarmup.filter || 'warming',
            loaded: true,
        };
        if (errorMessage) errorMessage.hidden = true;
        renderAntigravityWarmupControls();
        return true;
    } catch (error) {
        if (errorMessage) {
            errorMessage.textContent = AppState.antigravityWarmup.loaded
                ? '刷新失败，以下保留上次结果。请点击「刷新养号状态」重试。'
                : '养号状态加载失败，请点击「刷新养号状态」重试。';
            errorMessage.hidden = false;
        }
        if (!AppState.antigravityWarmup.loaded) {
            const summary = document.getElementById('antigravityWarmupSummary');
            if (summary) summary.textContent = '养号数量暂不可用';
        }
        if (showErrors) showStatus(error.message, 'error');
        return false;
    }
}

function renderAntigravityWarmupControls() {
    renderAntigravityWarmupAccounts();
    renderAntigravityWarmupBanAge();
    const defaultsForm = document.getElementById('antigravityWarmupDefaultsForm');
    if (defaultsForm && !defaultsForm.querySelector('input')) {
        defaultsForm.innerHTML = buildAntigravityWarmupConfigFields(
            AppState.antigravityWarmup.defaults,
            'warmup-default-'
        );
    }
    const groupsContainer = document.getElementById('antigravityWarmupIpGroups');
    if (!groupsContainer) return;
    const groups = Object.values(AppState.antigravityWarmup.ip_groups || {});
    groupsContainer.innerHTML = groups.length ? '<h5>同一出口的共享限制</h5>' + groups.map(group => `
        <div class="proxy-dialog-field">
            <code>${escapeHtml(group.ip_key)}</code>
            <span>档位 ${Number(group.level || 0) + 1}，当前组并发 ${group.limits?.ip_concurrency || 1}</span>
            <button type="button" class="batch-btn" data-warmup-ip="${encodeURIComponent(group.ip_key)}">配置</button>
        </div>
    `).join('') : '';
    groupsContainer.querySelectorAll('[data-warmup-ip]').forEach(button => {
        button.addEventListener('click', () => openAntigravityWarmupIpDialog(
            decodeURIComponent(button.dataset.warmupIp)
        ));
    });
}

async function saveAntigravityWarmupDefaults() {
    const form = document.getElementById('antigravityWarmupDefaultsForm');
    if (!form) return;
    try {
        const response = await fetch('./antigravity/warmup/defaults', {
            method: 'PUT',
            headers: getAuthHeaders(),
            body: JSON.stringify(readAntigravityWarmupConfigFields(form)),
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '保存养号默认参数失败');
        AppState.antigravityWarmup.defaults = data.defaults;
        form.innerHTML = '';
        renderAntigravityWarmupControls();
        showStatus('养号默认参数已保存', 'success');
    } catch (error) {
        showStatus(error.message, 'error');
    }
}

async function antigravityWarmupAction(filename, action, config = null) {
    const labels = { start: '开启', restart: '重新开始', cancel: '取消', resume: '恢复', complete: '提前完成' };
    if (['cancel', 'complete'].includes(action) && !confirm(`确定要${labels[action]} ${filename} 的养号吗？`)) {
        return false;
    }
    try {
        const response = await fetch(`./antigravity/warmup/${encodeURIComponent(filename)}`, {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({ action, config }),
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '养号操作失败');
        showStatus(`${filename}：${labels[action]}养号成功`, 'success');
        await AppState.antigravityCreds.refresh();
        return true;
    } catch (error) {
        showStatus(error.message, 'error');
        return false;
    }
}

async function batchAntigravityWarmup(action) {
    const manager = AppState.antigravityCreds;
    const filenames = Array.from(manager.selectedFiles);
    if (!filenames.length) {
        showStatus('请先选择要养号的账号', 'error');
        return;
    }
    const label = action === 'start' ? '开启' : '取消';
    if (!confirm(`确定要批量${label} ${filenames.length} 个账号的养号吗？`)) return;
    try {
        const response = await fetch('./antigravity/warmup/batch', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({ filenames, action }),
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '批量养号操作失败');
        const changed = Object.values(data.results || {}).filter(item => item.changed).length;
        showStatus(`批量${label}养号完成：${changed}/${filenames.length} 个账号状态已变更`, 'success');
        manager.selectedFiles.clear();
        await manager.refresh();
    } catch (error) {
        showStatus(error.message, 'error');
    }
}

function createAntigravityWarmupDialog(title) {
    const dialog = document.createElement('dialog');
    dialog.className = 'proxy-policy-dialog';
    dialog.setAttribute('aria-label', title);
    dialog.addEventListener('close', () => dialog.remove());
    document.body.appendChild(dialog);
    return dialog;
}

function openAntigravityWarmupDialog(filename) {
    const state = AppState.antigravityWarmup.accounts[filename];
    const config = state?.config || AppState.antigravityWarmup.defaults;
    const dialog = createAntigravityWarmupDialog(`配置养号：${filename}`);
    dialog.innerHTML = `
        <form class="proxy-policy-form" method="dialog">
            <div class="proxy-dialog-head">
                <h3>配置养号</h3>
                <button type="button" class="proxy-dialog-close" data-warmup-close aria-label="关闭">×</button>
            </div>
            <p class="proxy-dialog-copy">${escapeHtml(filename)}；当前状态：${escapeHtml(ANTIGRAVITY_WARMUP_STATUS_LABELS[state?.status || 'off'] || state.status)}。只使用真实业务流量。</p>
            <div id="warmupAccountFields">${buildAntigravityWarmupConfigFields(config, 'warmup-account-')}</div>
            <div class="proxy-dialog-actions">
                <button type="button" class="batch-btn batch-enable" data-warmup-action="start">开启养号</button>
                <button type="button" class="batch-btn" data-warmup-action="resume">恢复</button>
                <button type="button" class="batch-btn batch-disable" data-warmup-action="cancel">取消养号</button>
                <button type="button" class="batch-btn" data-warmup-action="complete">提前完成</button>
                <button type="button" class="batch-btn" data-warmup-action="restart">重新开始</button>
            </div>
        </form>
    `;
    const fields = dialog.querySelector('#warmupAccountFields');
    dialog.querySelector('[data-warmup-close]').addEventListener('click', () => dialog.close());
    dialog.querySelectorAll('[data-warmup-action]').forEach(button => {
        button.addEventListener('click', async () => {
            button.disabled = true;
            const action = button.dataset.warmupAction;
            const config = ['start', 'restart'].includes(action)
                ? readAntigravityWarmupConfigFields(fields)
                : null;
            if (await antigravityWarmupAction(filename, action, config)) dialog.close();
            button.disabled = false;
        });
    });
    dialog.showModal();
}

function openAntigravityWarmupIpDialog(ipKey) {
    const state = AppState.antigravityWarmup.ip_groups[ipKey];
    if (!state) return;
    const fields = ANTIGRAVITY_WARMUP_CONFIG_FIELDS.filter(([key]) => key.startsWith('ip_') || ['success_threshold', 'window_seconds', 'max_level'].includes(key));
    const dialog = createAntigravityWarmupDialog(`配置 IP 组：${ipKey}`);
    dialog.innerHTML = `
        <form class="proxy-policy-form" method="dialog">
            <div class="proxy-dialog-head">
                <h3>出口 IP 组渐进预算</h3>
                <button type="button" class="proxy-dialog-close" data-warmup-close aria-label="关闭">×</button>
            </div>
            <p class="proxy-dialog-copy">${escapeHtml(ipKey)}；组内账号共享此预算。</p>
            <div id="warmupIpFields">${buildAntigravityWarmupConfigFields(state.config, 'warmup-ip-', fields)}</div>
            <div class="proxy-dialog-actions">
                <button type="button" class="batch-btn batch-enable" data-warmup-save>保存组配置</button>
            </div>
        </form>
    `;
    const form = dialog.querySelector('#warmupIpFields');
    dialog.querySelector('[data-warmup-close]').addEventListener('click', () => dialog.close());
    dialog.querySelector('[data-warmup-save]').addEventListener('click', async event => {
        event.currentTarget.disabled = true;
        try {
            const response = await fetch(`./antigravity/warmup/ip-groups/${encodeURIComponent(ipKey)}`, {
                method: 'PUT',
                headers: getAuthHeaders(),
                body: JSON.stringify(readAntigravityWarmupConfigFields(form)),
            });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '保存 IP 组配置失败');
            showStatus('IP 组养号预算已保存', 'success');
            await loadAntigravityWarmupOverview();
            dialog.close();
        } catch (error) {
            showStatus(error.message, 'error');
            event.currentTarget.disabled = false;
        }
    });
    dialog.showModal();
}

// =====================================================================
// 凭证详情切换
// =====================================================================
async function toggleCredDetails(pathId) {
    await toggleCredDetailsCommon(pathId, AppState.creds);
}

async function toggleAntigravityCredDetails(pathId) {
    await toggleCredDetailsCommon(pathId, AppState.antigravityCreds);
}

async function toggleCredDetailsCommon(pathId, manager) {
    const details = document.getElementById('details-' + pathId);
    if (!details) return;

    const isShowing = details.classList.toggle('show');

    if (isShowing) {
        const contentDiv = details.querySelector('.cred-content');
        const filename = contentDiv.getAttribute('data-filename');
        const loaded = contentDiv.getAttribute('data-loaded');

        if (loaded === 'false' && filename) {
            contentDiv.textContent = '正在加载文件内容...';

            try {
                const modeParam = manager.type === 'antigravity' ? 'mode=antigravity' : 'mode=geminicli';
                const endpoint = `./creds/detail/${encodeURIComponent(filename)}?${modeParam}`;

                const response = await fetch(endpoint, { headers: getAuthHeaders() });

                const data = await response.json();
                if (response.ok && data.content) {
                    contentDiv.textContent = JSON.stringify(data.content, null, 2);
                    contentDiv.setAttribute('data-loaded', 'true');
                } else {
                    contentDiv.textContent = '无法加载文件内容: ' + (data.error || data.detail || '未知错误');
                }
            } catch (error) {
                contentDiv.textContent = '加载文件内容失败: ' + error.message;
            }
        }
    }
}

// =====================================================================
// 登录相关函数
// =====================================================================
async function login() {
    const password = document.getElementById('loginPassword').value;

    if (!password) {
        showStatus('请输入密码', 'error');
        return;
    }

    try {
        const response = await fetch('./auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ password })
        });

        const data = await response.json();

        if (response.ok) {
            AppState.authToken = data.token;
            localStorage.setItem('gcli2api_auth_token', AppState.authToken);
            document.getElementById('loginSection').classList.add('hidden');
            document.getElementById('mainSection').classList.remove('hidden');
            showStatus('登录成功', 'success');
            // 显示面板后初始化滑块
            requestAnimationFrame(() => {
                initTabSlider();
                triggerTabDataLoad('api-keys');
            });
        } else {
            showStatus(`登录失败: ${data.detail || data.error || '未知错误'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    }
}

async function autoLogin() {
    const savedToken = localStorage.getItem('gcli2api_auth_token');
    if (!savedToken) return false;

    AppState.authToken = savedToken;

    try {
        const response = await fetch('./config/get', {
            headers: {
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${AppState.authToken}`
            }
        });

        if (response.ok) {
            document.getElementById('loginSection').classList.add('hidden');
            document.getElementById('mainSection').classList.remove('hidden');
            showStatus('自动登录成功', 'success');
            // 显示面板后初始化滑块
            requestAnimationFrame(() => {
                initTabSlider();
                triggerTabDataLoad('api-keys');
            });
            return true;
        } else if (response.status === 401) {
            localStorage.removeItem('gcli2api_auth_token');
            AppState.authToken = '';
            return false;
        }
        return false;
    } catch (error) {
        return false;
    }
}

function logout() {
    stopAntigravityImportProgress();
    localStorage.removeItem('gcli2api_auth_token');
    AppState.authToken = '';
    document.getElementById('loginSection').classList.remove('hidden');
    document.getElementById('mainSection').classList.add('hidden');
    showStatus('已退出登录', 'info');
    const passwordInput = document.getElementById('loginPassword');
    if (passwordInput) passwordInput.value = '';
}

function handlePasswordEnter(event) {
    if (event.key === 'Enter') login();
}

// =====================================================================
// 标签页切换
// =====================================================================

// 更新滑块位置
function updateTabSlider(targetTab, animate = true) {
    const slider = document.querySelector('.tab-slider');
    const tabs = document.querySelector('.tabs');
    if (!slider || !tabs || !targetTab) return;

    // 获取按钮位置和容器宽度
    const tabLeft = targetTab.offsetLeft;
    const tabWidth = targetTab.offsetWidth;
    const tabsWidth = tabs.scrollWidth;

    // 使用 left 和 right 同时控制，确保动画同步
    const rightValue = tabsWidth - tabLeft - tabWidth;

    if (animate) {
        slider.style.left = `${tabLeft}px`;
        slider.style.right = `${rightValue}px`;
    } else {
        // 首次加载时不使用动画
        slider.style.transition = 'none';
        slider.style.left = `${tabLeft}px`;
        slider.style.right = `${rightValue}px`;
        // 强制重绘后恢复过渡
        slider.offsetHeight;
        slider.style.transition = '';
    }
}

// 初始化滑块位置
function initTabSlider() {
    const activeTab = document.querySelector('.tab.active');
    if (activeTab) {
        updateTabSlider(activeTab, false);
    }
}

function syncTabAccessibility() {
    document.querySelectorAll('.tab').forEach(tab => {
        if (tab.classList.contains('active')) {
            tab.setAttribute('aria-current', 'page');
        } else {
            tab.removeAttribute('aria-current');
        }
    });

    document.querySelectorAll('.tab-content').forEach(content => {
        content.setAttribute('aria-hidden', content.classList.contains('active') ? 'false' : 'true');
    });
}

// 页面加载和窗口大小变化时初始化滑块
document.addEventListener('DOMContentLoaded', () => {
    initTabSlider();
    syncTabAccessibility();
});
window.addEventListener('resize', () => {
    const activeTab = document.querySelector('.tab.active');
    if (activeTab) updateTabSlider(activeTab, false);
});

// ==================== 导航分组下拉 ====================

// 打开/关闭某个分组的下拉菜单（PC 控制面板导航）
function toggleTabDropdown(toggle) {
    const group = toggle.closest('.tab-group');
    if (!group) return;
    const isOpen = group.classList.contains('open');
    closeTabDropdowns();
    if (!isOpen) {
        positionTabDropdown(group);
        group.classList.add('open');
        toggle.setAttribute('aria-expanded', 'true');
    }
}

// 关闭全部分组下拉
function closeTabDropdowns() {
    document.querySelectorAll('.tab-group.open').forEach(group => {
        group.classList.remove('open');
        group.querySelector('.tab-group-toggle')?.setAttribute('aria-expanded', 'false');
    });
}

// 下拉用 fixed 定位，避免被 .tabs 的 overflow-x 裁剪
function positionTabDropdown(group) {
    const toggle = group.querySelector('.tab-group-toggle');
    const dropdown = group.querySelector('.tab-dropdown');
    if (!toggle || !dropdown) return;
    const rect = toggle.getBoundingClientRect();
    dropdown.style.left = `${rect.left}px`;
    dropdown.style.top = `${rect.bottom + 6}px`;
}

// 分组开关标签：有子项激活时显示「分组 · 子项」，否则只显示分组名
function updateGroupToggleLabel(group, itemText = null) {
    const toggle = group.querySelector('.tab-group-toggle');
    if (!toggle) return;
    const base = toggle.dataset.groupLabel || toggle.textContent;
    const caret = '<span class="tab-caret">▾</span>';
    toggle.innerHTML = (itemText ? `${base} · ${itemText}` : base) + caret;
}

function resetTabGroupLabels() {
    document.querySelectorAll('.tab-group').forEach(group => updateGroupToggleLabel(group, null));
}

document.addEventListener('click', (event) => {
    if (!event.target.closest('.tab-group')) closeTabDropdowns();
});
document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') closeTabDropdowns();
});
// 滚动时下拉与开关脱离，直接关闭
window.addEventListener('scroll', closeTabDropdowns, true);

function switchTab(tabName, sourceTab = null) {
    // 获取当前活动的内容区域
    const currentContent = document.querySelector('.tab-content.active');
    const targetContent = document.getElementById(tabName + 'Tab');

    // 如果点击的是当前标签页，不做任何操作
    if (currentContent === targetContent) return;

    if (tabName !== 'billing') stopBillingAutoRefresh();
    if (tabName !== 'model-stats') stopStatsAutoRefresh();
    if (tabName !== 'call-monitor') stopCallMonitorAutoRefresh();
    if (currentContent?.id === 'logsTab' && tabName !== 'logs') {
        disconnectWebSocket();
    }

    // 找到目标标签按钮（顶层 .tab 或分组下拉项 .tab-dropdown-item）
    const targetTab = sourceTab || document.querySelector(`.tab[onclick*="'${tabName}'"], .tab-dropdown-item[onclick*="'${tabName}'"]`);

    // 移除所有标签页与下拉项的active状态
    document.querySelectorAll('.tab').forEach(tab => {
        tab.classList.remove('active');
        tab.removeAttribute('aria-current');
    });
    document.querySelectorAll('.tab-dropdown-item').forEach(item => item.classList.remove('active'));
    resetTabGroupLabels();

    // 添加当前点击标签的active状态
    if (targetTab) {
        const group = targetTab.closest('.tab-group');
        if (group && targetTab.classList.contains('tab-dropdown-item')) {
            // 分组子项：高亮子项，滑块定位到分组开关，开关标签显示当前子项
            targetTab.classList.add('active');
            const toggle = group.querySelector('.tab-group-toggle');
            if (toggle) {
                toggle.classList.add('active');
                toggle.setAttribute('aria-current', 'page');
                updateGroupToggleLabel(group, targetTab.textContent.trim());
                updateTabSlider(toggle, true);
            }
            closeTabDropdowns();
        } else {
            targetTab.classList.add('active');
            targetTab.setAttribute('aria-current', 'page');
            // 更新滑块位置（带动画）
            updateTabSlider(targetTab, true);
        }
    }

    if (currentContent) {
        currentContent.classList.remove('active');
        currentContent.setAttribute('aria-hidden', 'true');
        currentContent.style.transition = '';
        currentContent.style.opacity = '';
        currentContent.style.transform = '';
    }

    if (targetContent) {
        targetContent.classList.add('active');
        targetContent.setAttribute('aria-hidden', 'false');

        if (currentContent) {
            targetContent.style.opacity = '0';
            targetContent.style.transform = 'translateX(12px)';
            targetContent.style.transition = 'none';
        }

        triggerTabDataLoad(tabName);

        if (currentContent) {
            requestAnimationFrame(() => {
                if (!targetContent.classList.contains('active')) return;
                targetContent.style.transition = 'opacity 0.18s ease-out, transform 0.18s ease-out';
                targetContent.style.opacity = '1';
                targetContent.style.transform = 'translateX(0)';
            });
        }
    }
}

// 标签页数据加载（从动画中分离出来）
function triggerTabDataLoad(tabName) {
    if (tabName !== 'antigravity') stopAntigravityImportProgress();
    if (tabName === 'api-keys') loadApiKeys();
    if (tabName === 'manage') AppState.creds.refresh();
    if (tabName === 'antigravity-manage') AppState.antigravityCreds.refresh();
    if (tabName === 'config') {
        loadConfig();
        loadProxyGroups({ silent: true });
    }
    if (tabName === 'antigravity') {
        syncAntigravityRefreshTokenProxy();
        startAntigravityImportProgress();
    }
    if (tabName === 'antigravity-manage') loadProxyGroups({ silent: true });
    if (tabName === 'billing') {
        loadBillingDashboard();
        startBillingAutoRefresh();
    }
    if (tabName === 'logs') connectWebSocket();
    if (tabName === 'model-stats') {
        loadModelStatsTab();
        startStatsAutoRefresh();
    }
    if (tabName === 'call-monitor') {
        loadCallMonitor();
        startCallMonitorAutoRefresh();
    }
}


// =====================================================================
// 密钥分发管理
// =====================================================================
function apiKeyStatusLabel(status) {
    return ({
        active: '可用',
        disabled: '已停用',
        revoked: '已吊销',
        expired: '已过期',
        quota_exhausted: '额度已用尽'
    })[status] || status || '未知';
}

function formatApiKeyAmount(value, currency = billingCurrency) {
    if (value === null || value === undefined || value === '') return '不限额';
    const amount = Number(value);
    const rounded = Number.isFinite(amount)
        ? Math.round((amount + Number.EPSILON) * 100) / 100
        : 0;
    return `${rounded.toFixed(2)} ${currency || 'CNY'}`;
}

function formatApiKeyDate(timestamp) {
    if (!timestamp) return '永不过期';
    return new Intl.DateTimeFormat('zh-CN', {
        timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', hour12: false
    }).format(new Date(Number(timestamp) * 1000));
}

function apiKeyDateInputValue(timestamp) {
    if (!timestamp) return '';
    const parts = new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', hour12: false
    }).formatToParts(new Date(Number(timestamp) * 1000));
    const values = Object.fromEntries(parts.map(part => [part.type, part.value]));
    return `${values.year}-${values.month}-${values.day}T${values.hour}:${values.minute}`;
}

function apiKeyExpiryPayload(value) {
    return value ? `${value}:00+08:00` : null;
}

function apiKeyName(apiKeyId) {
    return AppState.apiKeyItems.find(item => item.id === apiKeyId)?.name || apiKeyId || '未知密钥';
}

function updateBillingKeyFilter(items = AppState.apiKeyItems) {
    const select = document.getElementById('billingApiKeyFilter');
    if (!select) return;
    const selected = select.value;
    select.innerHTML = '<option value="">全部密钥</option>' + items.map(item =>
        `<option value="${escapeHtml(item.id)}">${escapeHtml(item.name)}${item.kind === 'environment' ? '（环境配置）' : ''}</option>`
    ).join('');
    if ([...select.options].some(option => option.value === selected)) select.value = selected;
    syncBillingQuotaPeriodControl();
}

function apiKeyAccountOptions(selected = '') {
    const accounts = AppState.apiKeyAccounts || [];
    const options = [`<option value=""${selected ? '' : ' selected'}>不绑定，使用凭证池</option>`];
    if (selected && !accounts.some(account => account.filename === selected)) {
        const status = AppState.apiKeyAccounts === null ? '当前绑定' : '已删除';
        options.push(`<option value="${escapeHtml(selected)}" selected>${escapeHtml(selected)}（${status}）</option>`);
    }
    accounts.forEach(account => {
        const label = `${account.email || account.filename}${account.email ? ` · ${account.filename}` : ''}${account.disabled ? '（已停用）' : ''}`;
        options.push(`<option value="${escapeHtml(account.filename)}"${account.filename === selected ? ' selected' : ''}>${escapeHtml(label)}</option>`);
    });
    return options.join('');
}

async function loadApiKeyAccounts() {
    let error = '';
    try {
        const response = await fetch('./api-keys/accounts', { headers: getAuthHeaders() });
        const data = await readJsonResponse(response, '加载账号列表失败');
        AppState.apiKeyAccounts = data.items || [];
    } catch (err) {
        AppState.apiKeyAccounts = null;
        error = err.message;
    }
    const select = document.getElementById('apiKeyCreateClaudeCredential');
    if (select) {
        const selected = select.value;
        select.innerHTML = apiKeyAccountOptions(selected);
        select.disabled = AppState.apiKeyAccounts === null;
    }
    const status = document.getElementById('apiKeyAccountStatus');
    if (status) {
        status.textContent = error ? `账号列表加载失败：${error}；请点击刷新重试。` : 'Gemini / Claude 共用所选账号。';
    }
}

function apiKeyFusionOptions(selected = 'inherit') {
    return [['inherit', '跟随账号 / 全局'], ['on', '单独开启'], ['off', '单独关闭']].map(([value, label]) =>
        `<option value="${value}"${selected === value ? ' selected' : ''}>${label}</option>`).join('');
}

function apiKeyThinkingOptions(selected = 'inherit') {
    return [['inherit', '跟随全局策略'], ['auto', '允许思考（按请求）'], ['lowest', '不允许提档 · 最低档'], ['off', '优先不思考']]
        .map(([value, label]) => `<option value="${value}"${selected === value ? ' selected' : ''}>${label}</option>`).join('');
}

function apiKeyPolicyModelOptions(selected = '') {
    const models = [...(AppState.apiKeyPolicyModels || [])];
    if (selected && !models.includes(selected)) models.unshift(selected);
    return `<option value=""${selected ? '' : ' selected'}>不限模型</option>` + models.map(model =>
        `<option value="${escapeHtml(model)}"${selected === model ? ' selected' : ''}>${escapeHtml(model)}</option>`).join('');
}

async function loadApiKeyPolicyModels() {
    try {
        const response = await fetch('./api-keys/models', { headers: getAuthHeaders() });
        const data = await readJsonResponse(response, '读取模型目录失败');
        AppState.apiKeyPolicyModels = data.items;
    } catch (_) {
        AppState.apiKeyPolicyModels = null;
    }
    const select = document.getElementById('apiKeyCreateAllowedModel');
    if (select) {
        select.innerHTML = apiKeyPolicyModelOptions(select.value);
        select.disabled = AppState.apiKeyPolicyModels === null;
    }
    const status = document.getElementById('apiKeyModelPolicyStatus');
    if (status) status.textContent = AppState.apiKeyPolicyModels === null
        ? '模型目录加载失败，已有模型限制保留，请刷新重试。'
        : '仅允许模型按网关执行模型判断，不匹配的请求会被拒绝；目录不代表账号可用额度。Key 融合设置优先于账号和全局。';
}

const apiKeyLimitFields = {
    day_rpm: '工作日白天每分钟上限', day_total: '工作日白天时段总额度',
    night_rpm: '其他时间每分钟上限', night_total: '其他时间时段总额度'
};

function apiKeyLimitEditor(item, title) {
    return `<fieldset class="api-key-limits" data-limit-fields><legend>${title}</legend>
        <label><input type="checkbox" data-field="limit_enabled" ${item.limit_enabled ? 'checked' : ''}> 启用限流</label>
        <small>${escapeHtml(item.limit_schedule || '')} · 每把密钥按请求次数独立计数，每个连续时段独立计算总额度，留空表示该项不限。</small>
        <div class="api-key-editor">${Object.entries(apiKeyLimitFields).map(([field, label]) =>
            `<label>${label}<input data-field="${field}" type="number" min="1" step="1"
                max="9007199254740991" placeholder="不限" value="${escapeHtml(String(item[field] ?? ''))}"></label>`
        ).join('')}</div></fieldset>`;
}

function readApiKeyLimits(container) {
    const limits = {limit_enabled: container.querySelector('[data-field="limit_enabled"]').checked};
    for (const field of Object.keys(apiKeyLimitFields)) {
        const input = container.querySelector(`[data-field="${field}"]`);
        if (!input.reportValidity()) return null;
        limits[field] = input.value === '' ? null : input.valueAsNumber;
    }
    return limits;
}

function openApiKeyCreate() {
    const panel = document.getElementById('apiKeyCreatePanel');
    if (!panel.open) panel.showModal();
    document.getElementById('apiKeyCreateName').focus();
}

function toggleApiKeyPanel(button) {
    let panel = document.getElementById(button.getAttribute('aria-controls'));
    if (!panel) return;
    if (panel.tagName !== 'DIALOG') {
        const dialog = document.createElement('dialog');
        dialog.id = panel.id;
        dialog.className = 'api-key-settings-dialog';
        dialog.setAttribute('aria-label', panel.id === 'apiKeyBatchPanel' ? '批量限流设置' : '管理密钥设置');
        const heading = document.createElement('div');
        heading.className = 'api-key-panel-heading';
        const title = document.createElement('h3');
        title.textContent = panel.id === 'apiKeyBatchPanel' ? '批量限流设置' : '管理密钥设置';
        const close = document.createElement('button');
        close.type = 'button'; close.className = 'api-key-refresh'; close.textContent = '关闭';
        close.addEventListener('click', () => dialog.close());
        heading.append(title, close);
        dialog.append(heading, ...panel.childNodes);
        const status = document.createElement('p'); status.className = 'api-key-dialog-feedback'; status.setAttribute('role', 'status');
        dialog.append(status);
        panel.replaceWith(dialog); panel = dialog;
        panel.addEventListener('close', () => { button.setAttribute('aria-expanded', 'false'); if (button.isConnected) button.focus(); });
    }
    button.setAttribute('aria-haspopup', 'dialog');
    button.setAttribute('aria-expanded', 'true');
    if (!panel.open) panel.showModal();
}

function apiKeyDialogFeedback(container, message, error = false) {
    const dialog = container?.closest('dialog') || container?.querySelector('dialog[open]');
    const status = dialog?.querySelector('.api-key-dialog-feedback');
    if (status) { status.textContent = message; status.dataset.error = String(error); }
}

let apiKeySearchTimer;
let apiKeySearchRequest;
let apiKeySearchVersion = 0;

function clearApiKeyFilters() {
    document.getElementById('apiKeySearch').value = '';
    document.getElementById('apiKeyStatusFilter').value = '';
    filterApiKeys();
}

function apiKeyMatches(item, query, status) {
    const terms = query.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
    const account = (AppState.apiKeyAccounts || []).find(a => a.filename === item.claude_credential_name);
    const text = [item.name, item.key_prefix, `gcli_${item.key_prefix}_`, item.claude_credential_name,
        account?.email, item.allowed_model].filter(Boolean).join(' ').toLocaleLowerCase();
    return (!status || item.effective_status === status) && terms.every(term => text.includes(term));
}

function filterApiKeys() {
    clearTimeout(apiKeySearchTimer);
    apiKeySearchRequest?.abort();
    const version = ++apiKeySearchVersion;
    const query = (document.getElementById('apiKeySearch')?.value || '').trim();
    const status = document.getElementById('apiKeyStatusFilter')?.value || '';
    // A pasted full key is verified server-side; its prefix alone is not proof of a match.
    if (/^gcli_[^_]+_.+$/.test(query)) {
        applyApiKeyFilter(() => false, '正在精确检索完整密钥…');
        apiKeySearchTimer = setTimeout(async () => {
            const controller = new AbortController();
            apiKeySearchRequest = controller;
            try {
                const response = await fetch('./api-keys/lookup', {
                    method: 'POST', headers: {...getAuthHeaders(), 'Content-Type': 'application/json'},
                    body: JSON.stringify({api_key: query}), signal: controller.signal, cache: 'no-store'
                });
                const result = await readJsonResponse(response, '完整密钥检索失败');
                if (version !== apiKeySearchVersion) return;
                applyApiKeyFilter(item => item.id === result.id && (!status || item.effective_status === status));
            } catch (error) {
                if (version !== apiKeySearchVersion || error.name === 'AbortError') return;
                applyApiKeyFilter(() => false, '完整密钥检索失败，请重试。');
            }
        }, 250);
        return;
    }
    applyApiKeyFilter(item => apiKeyMatches(item, query, status));
}

function applyApiKeyFilter(matches, message = '') {
    let visible = 0;
    for (const item of (AppState.apiKeyDirectoryItems || [])) {
        const card = document.getElementById(`api-key-card-${item.id}`);
        if (!card) continue;
        card.hidden = !matches(item);
        if (!card.hidden) visible++;
        else {
            const checkbox = card.querySelector('[data-select-key]');
            if (checkbox) checkbox.checked = false;
        }
    }
    const count = document.getElementById('apiKeyResultCount');
    if (count) count.textContent = message || `显示 ${visible} / ${(AppState.apiKeyDirectoryItems || []).length} 把密钥`;
    const empty = document.getElementById('apiKeyNoResults');
    if (empty) empty.hidden = visible > 0 || !!message;
    updateApiKeySelection();
}

async function fetchAllApiKeys() {
    const items = new Map();
    let page = 1;
    while (true) {
        const response = await fetch(`./api-keys?page_size=100&page=${page}`, {headers: getAuthHeaders()});
        const data = await readJsonResponse(response, '加载密钥失败');
        for (const item of (data.items || [])) items.set(item.id, item);
        if (!data.items?.length || page * 100 >= data.total || data.items.length < 100) break;
        page++;
    }
    return {items: [...items.values()]};
}

function updateApiKeySelection() {
    const choices = Array.from(document.querySelectorAll('#apiKeyList article:not([hidden]) [data-select-key]'));
    const count = choices.filter(input => input.checked).length;
    const batch = document.getElementById('apiKeyBatch');
    if (!batch) return;
    batch.querySelector('[data-selected-count]').textContent = `已选 ${count} 把密钥${count > 100 ? '，每次最多选择 100 把' : ''}`;
    batch.querySelector('button').disabled = count === 0 || count > 100;
    const all = batch.querySelector('[data-select-all]');
    all.checked = choices.length > 0 && count === choices.length;
    all.indeterminate = count > 0 && count < choices.length;
}

function selectAllApiKeys(checked) {
    document.querySelectorAll('#apiKeyList article:not([hidden]) [data-select-key]').forEach((input, index) => { input.checked = checked && index < 100; });
    updateApiKeySelection();
}

async function saveBatchKeyLimits(button) {
    const keyIds = Array.from(document.querySelectorAll('#apiKeyList [data-select-key]:checked'), input => input.value);
    const batch = button.closest('fieldset[data-batch]');
    const limits = readApiKeyLimits(batch);
    if (!keyIds.length || keyIds.length > 100 || !limits) return;
    batch.disabled = true;
    apiKeyDialogFeedback(batch, '正在保存…');
    try {
        const response = await fetch('./api-keys/batch-limits', {
            method: 'POST', headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify({key_ids: keyIds, ...limits})
        });
        const result = await readJsonResponse(response, '批量保存失败');
        showStatus(`已保存 ${result.updated} 把密钥的限流设置`, 'success');
        await loadApiKeys({silent: true});
    } catch (error) {
        apiKeyDialogFeedback(batch, `保存失败：${error.message}`, true);
        showStatus(`批量保存失败: ${error.message}`, 'error');
    } finally {
        batch.disabled = false;
    }
}

function renderApiKeys(items) {
    const list = document.getElementById('apiKeyList');
    if (!list) return;
    AppState.apiKeyDirectoryItems = items;
    const overview = document.getElementById('apiKeyOverview');
    if (overview) overview.innerHTML = [
        ['密钥总数', items.length],
        ['可用', items.filter(item => item.effective_status === 'active').length],
        ['需关注', items.filter(item => ['expired', 'quota_exhausted'].includes(item.effective_status)).length],
        ['已停用 / 吊销', items.filter(item => ['disabled', 'revoked'].includes(item.effective_status)).length]
    ].map(([label, count]) => `<div><span>${label}</span><strong>${count}</strong></div>`).join('');
    const editableKey = items.find(item => item.kind === 'managed' && item.status !== 'revoked');
    const batch = editableKey ? `<div class="api-key-batch"><div class="api-key-batch-toolbar"><button type="button" class="api-key-refresh" aria-expanded="false" aria-controls="apiKeyBatchPanel" onclick="toggleApiKeyPanel(this)">批量限流设置</button><span>仅对勾选的密钥生效 · 每次最多 100 把</span></div><div id="apiKeyBatchPanel" hidden><fieldset id="apiKeyBatch" data-batch class="api-key-card"><legend>批量设置</legend>
        <label><input type="checkbox" data-select-all onchange="selectAllApiKeys(this.checked)"> 选择当前结果（最多 100 把）</label>
        ${apiKeyLimitEditor({limit_enabled: true, limit_schedule: editableKey.limit_schedule}, '批量密钥级限流')}
        <div class="api-key-actions"><button type="button" class="api-key-primary" disabled onclick="saveBatchKeyLimits(this)">保存到所选密钥</button>
        <span data-selected-count aria-live="polite">已选 0 把密钥</span></div></fieldset></div></div>` : '';
    const activeDialog = list.querySelector('dialog[open]');
    const returnControl = activeDialog?.id;
    activeDialog?.close();
    list.innerHTML = batch + items.map(item => {
        const managed = item.kind === 'managed';
        const editable = managed && item.status !== 'revoked';
        const quotaAmount = item.quota_amount;
        const used = Number(item.quota_used) || 0;
        const limit = quotaAmount === null ? null : Number(quotaAmount);
        const percent = limit === null ? 0 : (limit <= 0 ? 100 : Math.min(100, used / limit * 100));
        const prefix = managed ? `gcli_${item.key_prefix}_…` : 'API_PASSWORD / PASSWORD';
        const resetText = item.reset_mode === 'monthly' ? '每月自动重置' : (managed ? '手动重置' : '不限额');
        return `<article class="api-key-card" id="api-key-card-${escapeHtml(item.id)}">
            <div class="api-key-card-head">
                <div>
                    <span class="api-key-kind">${managed ? '独立密钥' : '环境密钥 · 只读'}</span>
                    <h3>${editable ? `<label><input type="checkbox" data-select-key value="${escapeHtml(item.id)}" onchange="updateApiKeySelection()"> ${escapeHtml(item.name)}</label>` : escapeHtml(item.name)}</h3>
                    <code>${escapeHtml(prefix)}</code>
                </div>
            </div>
                <span class="api-key-status status-${escapeHtml(item.effective_status)}">${escapeHtml(apiKeyStatusLabel(item.effective_status))}</span>
            <div class="api-key-metrics">
                <div class="api-key-usage-metric">
                    <span>已用额度</span>
                    <strong>${escapeHtml(formatBillingNumber(item.quota_tokens_used))} Tokens</strong>
                    <small>花费 ${escapeHtml(formatApiKeyAmount(item.quota_used, item.currency))}</small>
            ${limit === null ? '' : `<div class="api-key-progress" aria-label="额度使用 ${Math.round(percent)}%"><span style="width:${percent}%"></span></div>`}
                </div>
                <div><span>剩余额度</span><strong>${escapeHtml(formatApiKeyAmount(item.quota_remaining, item.currency))}</strong></div>
                <div><span>重置策略</span><strong>${escapeHtml(resetText)}</strong></div>
                <div><span>到期时间</span><strong>${escapeHtml(formatApiKeyDate(item.expires_at))}</strong></div>
            </div>
            ${editable ? `<div class="api-key-quick-actions"><button type="button" class="api-key-refresh api-key-toggle" onclick="setApiKeyEnabled('${escapeHtml(item.id)}', ${item.status !== 'disabled'})">${item.status === 'disabled' ? '启用' : '停用'}</button><button type="button" class="api-key-primary" onclick="copyApiKey('${escapeHtml(item.id)}', this)"${item.secret_available ? '' : ' disabled title="旧密钥未保存可恢复密文"'}>${item.secret_available ? '复制密钥' : '旧密钥不可恢复'}</button><button type="button" class="api-key-refresh" aria-expanded="false" aria-controls="api-key-settings-${escapeHtml(item.id)}" onclick="toggleApiKeyPanel(this)">管理设置</button></div><div id="api-key-settings-${escapeHtml(item.id)}" class="api-key-settings" hidden><div class="api-key-editor">
                <label>名称<input data-field="name" type="text" maxlength="100" value="${escapeHtml(item.name)}"></label>
                <label>金额额度（${escapeHtml(item.currency)}）<input data-field="quota_amount" type="number" min="0" step="0.01" value="${quotaAmount === null ? '' : escapeHtml(quotaAmount)}" placeholder="留空为不限额"></label>
                <label>重置方式<select data-field="reset_mode"><option value="manual"${item.reset_mode === 'manual' ? ' selected' : ''}>手动重置</option><option value="monthly"${item.reset_mode === 'monthly' ? ' selected' : ''}>每月重置</option></select></label>
                <label>到期时间<input data-field="expires_at" type="datetime-local" value="${escapeHtml(apiKeyDateInputValue(item.expires_at))}"></label>
                <label>绑定账号<select data-field="claude_credential_name"${AppState.apiKeyAccounts === null ? ' disabled' : ''}>${apiKeyAccountOptions(item.claude_credential_name || '')}</select><small>Gemini / Claude 共用此账号；不可用时不自动换号。</small></label>
                <label>提示词融合<select data-field="prompt_fusion_mode">${apiKeyFusionOptions(item.prompt_fusion_mode || 'inherit')}</select></label>
                <label>思考策略<select data-field="thinking_policy">${apiKeyThinkingOptions(item.thinking_policy || 'inherit')}</select><small>控制该密钥是否允许提高模型思考等级；不跟随全局时可单独压到最低档或关闭。</small></label>
                <label>仅允许模型<select data-field="allowed_model"${AppState.apiKeyPolicyModels === null ? ' disabled' : ''}>${apiKeyPolicyModelOptions(item.allowed_model || '')}</select><small>按执行模型限制，不自动降级到其他模型。</small></label>
            </div>
            ${apiKeyLimitEditor(item, '密钥级限流')}
            <div class="api-key-actions">
                <button type="button" class="api-key-primary" onclick="saveApiKey('${escapeHtml(item.id)}')">保存设置</button>
                ${item.reset_mode === 'manual' ? `<button type="button" onclick="resetApiKeyQuota('${escapeHtml(item.id)}')">重置额度</button>` : ''}
                <button type="button" class="danger" onclick="revokeApiKey('${escapeHtml(item.id)}')">吊销</button>
            </div></div>` : `<p class="api-key-readonly">${managed ? '该密钥已吊销，仅保留历史账单。' : '环境配置密钥继续兼容原有调用，只读且不受额度限制。'}</p>`}
        </article>`;
    }).join('') + `<div id="apiKeyNoResults" class="api-key-empty" hidden><strong>${items.length ? '没有匹配的密钥' : '创建第一把密钥'}</strong><p>${items.length ? '试试其他关键词，或清除状态筛选。' : '为每个调用方分配独立密钥，分别管理额度与权限。'}</p></div>`;
    filterApiKeys();
    if (returnControl) [...list.querySelectorAll('[aria-controls]')].find(button => button.getAttribute('aria-controls') === returnControl)?.focus();
}

async function loadApiKeys({ silent = false } = {}) {
    if (AppState.apiKeysLoading) return;
    AppState.apiKeysLoading = true;
    const refresh = document.querySelector('#api-keysTab .api-key-refresh');
    if (refresh) refresh.disabled = true;
    const list = document.getElementById('apiKeyList');
    if (list && !silent) list.innerHTML = '<div class="api-key-empty">正在加载密钥…</div>';
    try {
        const [data] = await Promise.all([
            fetchAllApiKeys(),
            loadApiKeyAccounts(),
            loadApiKeyPolicyModels()
        ]);
        AppState.apiKeyItems = data.items || [];
        renderApiKeys(AppState.apiKeyItems);
        updateBillingKeyFilter();
    } catch (error) {
        if (list) list.innerHTML = `<div class="api-key-empty">${escapeHtml(error.message)}</div>`;
        if (!silent) showStatus(`密钥加载失败: ${error.message}`, 'error');
    } finally {
        AppState.apiKeysLoading = false;
        if (refresh) refresh.disabled = false;
    }
}

async function createApiKey(event) {
    event.preventDefault();
    const name = document.getElementById('apiKeyCreateName')?.value.trim();
    const quotaValue = document.getElementById('apiKeyCreateQuota')?.value.trim();
    const resetMode = document.getElementById('apiKeyCreateReset')?.value || 'manual';
    const expiresValue = document.getElementById('apiKeyCreateExpires')?.value || '';
    if (!name) {
        showStatus('请输入密钥名称', 'error');
        return false;
    }
    const payload = {
        name,
        quota_amount: quotaValue === '' ? null : quotaValue,
        reset_mode: resetMode,
        expires_at: apiKeyExpiryPayload(expiresValue),
        claude_credential_name: document.getElementById('apiKeyCreateClaudeCredential')?.value.trim() || '',
        prompt_fusion_mode: document.getElementById('apiKeyCreateFusionMode')?.value || 'inherit',
        thinking_policy: document.getElementById('apiKeyCreateThinkingPolicy')?.value || 'inherit',
        allowed_model: document.getElementById('apiKeyCreateAllowedModel')?.value || ''
    };
    const submit = document.querySelector('#apiKeyCreateForm button[type=submit]');
    if (submit?.disabled) return false;
    if (submit) { submit.disabled = true; submit.textContent = '创建中…'; }
    const feedback = document.getElementById('apiKeyCreateFeedback');
    if (feedback) feedback.textContent = '';
    try {
        const response = await fetch('./api-keys', {
            method: 'POST', headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        await readJsonResponse(response, '创建密钥失败');
        document.getElementById('apiKeyCreateForm')?.reset();
        document.getElementById('apiKeyCreatePanel').close();
        showStatus('密钥已创建，可随时在列表中复制', 'success');
        await loadApiKeys({ silent: true });
    } catch (error) {
        if (feedback) feedback.textContent = `创建密钥失败：${error.message}`;
        showStatus(`创建密钥失败: ${error.message}`, 'error');
    } finally {
        if (submit) { submit.disabled = false; submit.textContent = '创建密钥'; }
    }
    return false;
}

function copyTextFast(value) {
    const previousFocus = document.activeElement;
    const textarea = document.createElement('textarea');
    textarea.value = value;
    textarea.setAttribute('readonly', '');
    textarea.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0;';
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    let copied = false;
    try { copied = document.execCommand('copy'); } catch (_) { copied = false; }
    textarea.remove();
    previousFocus?.focus({ preventScroll: true });
    return copied;
}

async function cpUrl(el) {
    const value = el?.textContent?.trim() || '';
    if (!value) return;
    try {
        await writeApiKeyToClipboard(value);
        const old = el.style.background;
        el.style.background = '#b7f0b7';
        setTimeout(() => { el.style.background = old; }, 800);
        showStatus('地址已复制', 'success');
    } catch (_) {
        showCopyTextDialog(value, '手动复制地址');
    }
}

function showCopyTextDialog(value, title) {
    document.getElementById('copyTextDialog')?.remove();
    const dialog = document.createElement('dialog');
    dialog.id = 'copyTextDialog';
    const heading = document.createElement('h3');
    heading.textContent = title;
    const input = document.createElement('textarea');
    input.value = value;
    input.readOnly = true;
    input.setAttribute('aria-label', title);
    input.style.cssText = 'width:100%;min-width:260px;';
    const hint = document.createElement('p');
    hint.textContent = '已选中文字，请按 Ctrl+C / ⌘C，或长按复制。';
    const close = document.createElement('button');
    close.type = 'button';
    close.textContent = '关闭';
    close.onclick = () => dialog.close();
    dialog.append(heading, input, hint, close);
    dialog.addEventListener('close', () => { input.value = ''; dialog.remove(); }, { once: true });
    document.body.appendChild(dialog);
    dialog.showModal();
    input.focus();
    input.select();
}

async function writeApiKeyToClipboard(value) {
    if (copyTextFast(value)) return;
    try {
        if (navigator.clipboard?.writeText) {
            let timeout;
            try {
                await Promise.race([
                    navigator.clipboard.writeText(value),
                    new Promise((_, reject) => { timeout = setTimeout(() => reject(new Error('剪贴板响应超时')), 1000); })
                ]);
            } finally { clearTimeout(timeout); }
            return;
        }
    } catch (_) {
        // 浏览器拒绝 Clipboard API 时继续使用兼容复制方式。
    }
    throw new Error('浏览器未允许复制操作');
}

// 非 JSON 响应（例如框架返回的纯文本 500）也要给出可读错误，
// 而不是让 JSON.parse 抛出 "Unexpected token ..."，掩盖真正的服务端状态。
async function readJsonResponse(response, fallbackMessage) {
    const text = await response.text();
    let data = null;
    if (text) {
        try {
            data = JSON.parse(text);
        } catch (_) {
            data = null;
        }
    }
    if (response.ok) return data || {};
    const detail = data && (data.detail || data.message);
    if (detail) {
        throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
    }
    const snippet = text.trim().slice(0, 120);
    throw new Error(`${fallbackMessage}（HTTP ${response.status}${snippet ? '：' + snippet : ''}）`);
}

async function copyApiKey(apiKeyId) {
    const button = arguments[1];
    if (button?.disabled) return;
    if (button) { button.disabled = true; button.textContent = '读取中…'; }
    try {
        const response = await fetch(`./api-keys/${encodeURIComponent(apiKeyId)}/secret`, {
            headers: getAuthHeaders(),
            cache: 'no-store',
            signal: AbortSignal.timeout(10000)
        });
        const data = await readJsonResponse(response, '读取密钥失败');
        try {
            await writeApiKeyToClipboard(data.api_key);
            showStatus('密钥已复制，可直接粘贴使用', 'success');
        } catch (_) {
            showCopyTextDialog(data.api_key, '手动复制密钥');
        }
    } catch (error) {
        showStatus(`复制密钥失败: ${error.message}`, 'error');
    } finally {
        if (button) { button.disabled = false; button.textContent = '复制密钥'; }
    }
}

async function patchApiKey(apiKeyId, payload, successMessage) {
    const response = await fetch(`./api-keys/${encodeURIComponent(apiKeyId)}`, {
        method: 'PATCH', headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    });
    await readJsonResponse(response, '更新密钥失败');
    showStatus(successMessage, 'success');
    await loadApiKeys({ silent: true });
}

async function saveApiKey(apiKeyId) {
    const card = document.getElementById(`api-key-card-${apiKeyId}`);
    if (!card) return;
    if (card.dataset.saving === 'true') return;
    const quotaValue = card.querySelector('[data-field="quota_amount"]')?.value.trim() || '';
    try {
        const limits = readApiKeyLimits(card);
        if (!limits) return;
        card.dataset.saving = 'true';
        apiKeyDialogFeedback(card, '正在保存…');
        card.querySelectorAll('dialog .api-key-actions button').forEach(button => button.disabled = true);
        await patchApiKey(apiKeyId, {
            ...limits,
            name: card.querySelector('[data-field="name"]')?.value.trim(),
            quota_amount: quotaValue === '' ? null : quotaValue,
            reset_mode: card.querySelector('[data-field="reset_mode"]')?.value,
            expires_at: apiKeyExpiryPayload(card.querySelector('[data-field="expires_at"]')?.value || ''),
            claude_credential_name: card.querySelector('[data-field="claude_credential_name"]')?.value.trim() || '',
            prompt_fusion_mode: card.querySelector('[data-field="prompt_fusion_mode"]')?.value || 'inherit',
            thinking_policy: card.querySelector('[data-field="thinking_policy"]')?.value || 'inherit',
            allowed_model: card.querySelector('[data-field="allowed_model"]')?.value || ''
        }, '密钥设置已保存');
    } catch (error) {
        apiKeyDialogFeedback(card, `保存失败：${error.message}`, true);
        showStatus(`保存失败: ${error.message}`, 'error');
    } finally {
        delete card.dataset.saving;
        card.querySelectorAll('dialog .api-key-actions button').forEach(button => button.disabled = false);
    }
}

async function setApiKeyEnabled(apiKeyId, currentlyEnabled) {
    try {
        await patchApiKey(apiKeyId, { status: currentlyEnabled ? 'disabled' : 'active' }, currentlyEnabled ? '密钥已停用' : '密钥已启用');
    } catch (error) {
        showStatus(`状态更新失败: ${error.message}`, 'error');
    }
}

async function resetApiKeyQuota(apiKeyId) {
    if (!confirm('确定将该密钥当前周期的已用金额重置为 0 吗？历史账单会继续保留。')) return;
    try {
        const response = await fetch(`./api-keys/${encodeURIComponent(apiKeyId)}/quota-resets`, { method: 'POST', headers: getAuthHeaders() });
        await readJsonResponse(response, '重置额度失败');
        showStatus('密钥额度已重置', 'success');
        await loadApiKeys({ silent: true });
    } catch (error) {
        showStatus(`重置额度失败: ${error.message}`, 'error');
    }
}

async function revokeApiKey(apiKeyId) {
    if (!confirm('确定吊销该密钥吗？吊销后不可恢复，但历史账单会保留。')) return;
    try {
        const response = await fetch(`./api-keys/${encodeURIComponent(apiKeyId)}`, { method: 'DELETE', headers: getAuthHeaders() });
        await readJsonResponse(response, '吊销密钥失败');
        showStatus('密钥已吊销', 'success');
        await loadApiKeys({ silent: true });
    } catch (error) {
        showStatus(`吊销失败: ${error.message}`, 'error');
    }
}


// =====================================================================
// OAuth认证相关函数
// =====================================================================
async function startAuth() {
    const projectId = document.getElementById('projectId').value.trim();
    AppState.currentProjectId = projectId || null;

    const btn = document.getElementById('getAuthBtn');
    btn.disabled = true;
    btn.textContent = '正在获取认证链接...';

    try {
        const requestBody = projectId ? { project_id: projectId } : {};
        showStatus(projectId ? '使用指定的项目ID生成认证链接...' : '将尝试自动检测项目ID，正在生成认证链接...', 'info');

        const response = await fetch('./auth/start', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify(requestBody)
        });

        const data = await response.json();

        if (response.ok) {
            document.getElementById('authUrl').href = data.auth_url;
            document.getElementById('authUrl').textContent = data.auth_url;
            document.getElementById('authUrlSection').classList.remove('hidden');

            const msg = data.auto_project_detection
                ? '认证链接已生成（将在认证完成后自动检测项目ID），请点击链接完成授权'
                : `认证链接已生成（项目ID: ${data.detected_project_id}），请点击链接完成授权`;
            showStatus(msg, 'info');
            AppState.authInProgress = true;
        } else {
            showStatus(`错误: ${data.error || '获取认证链接失败'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = '获取认证链接';
    }
}

async function getCredentials() {
    if (!AppState.authInProgress) {
        showStatus('请先获取认证链接并完成授权', 'error');
        return;
    }

    const btn = document.getElementById('getCredsBtn');
    btn.disabled = true;
    btn.textContent = '等待OAuth回调中...';

    try {
        showStatus('正在等待OAuth回调，这可能需要一些时间...', 'info');

        const requestBody = AppState.currentProjectId ? { project_id: AppState.currentProjectId } : {};

        const response = await fetch('./auth/callback', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify(requestBody)
        });

        const data = await response.json();

        if (response.ok) {
            document.getElementById('credentialsContent').textContent = JSON.stringify(data.credentials, null, 2);

            const msg = data.auto_detected_project
                ? `✅ 认证成功！项目ID已自动检测为: ${data.credentials.project_id}，文件已保存到: ${data.file_path}`
                : `✅ 认证成功！文件已保存到: ${data.file_path}`;
            showStatus(msg, 'success');

            document.getElementById('credentialsSection').classList.remove('hidden');
            AppState.authInProgress = false;
        } else if (data.requires_project_selection && data.available_projects) {
            let projectOptions = "请选择一个项目：\n\n";
            data.available_projects.forEach((project, index) => {
                projectOptions += `${index + 1}. ${project.name} (${project.project_id})\n`;
            });
            projectOptions += `\n请输入序号 (1-${data.available_projects.length}):`;

            const selection = prompt(projectOptions);
            const projectIndex = parseInt(selection) - 1;

            if (projectIndex >= 0 && projectIndex < data.available_projects.length) {
                AppState.currentProjectId = data.available_projects[projectIndex].project_id;
                btn.textContent = '重新尝试获取认证文件';
                showStatus(`使用选择的项目重新尝试...`, 'info');
                setTimeout(() => getCredentials(), 1000);
                return;
            } else {
                showStatus('无效的选择，请重新开始认证', 'error');
            }
        } else if (data.requires_manual_project_id) {
            const userProjectId = prompt('无法自动检测项目ID，请手动输入您的Google Cloud项目ID:');
            if (userProjectId && userProjectId.trim()) {
                AppState.currentProjectId = userProjectId.trim();
                btn.textContent = '重新尝试获取认证文件';
                showStatus('使用手动输入的项目ID重新尝试...', 'info');
                setTimeout(() => getCredentials(), 1000);
                return;
            } else {
                showStatus('需要项目ID才能完成认证，请重新开始并输入正确的项目ID', 'error');
            }
        } else {
            showStatus(`❌ 错误: ${data.error || '获取认证文件失败'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = '获取认证文件';
    }
}

// =====================================================================
// Antigravity 认证相关函数
// =====================================================================
async function startAntigravityAuth() {
    const btn = document.getElementById('getAntigravityAuthBtn');
    btn.disabled = true;
    btn.textContent = '生成认证链接中...';

    try {
        showStatus('正在生成 Antigravity 认证链接...', 'info');

        const response = await fetch('./auth/start', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({ mode: 'antigravity' })
        });

        const data = await response.json();

        if (response.ok) {
            AppState.antigravityAuthState = data.state;
            AppState.antigravityAuthInProgress = true;

            const authUrlLink = document.getElementById('antigravityAuthUrl');
            authUrlLink.href = data.auth_url;
            authUrlLink.textContent = data.auth_url;
            document.getElementById('antigravityAuthUrlSection').classList.remove('hidden');

            showStatus('✅ Antigravity 认证链接已生成！请点击链接完成授权', 'success');
        } else {
            showStatus(`❌ 错误: ${data.error || '生成认证链接失败'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = '获取 Antigravity 认证链接';
    }
}

async function getAntigravityCredentials() {
    if (!AppState.antigravityAuthInProgress) {
        showStatus('请先获取 Antigravity 认证链接并完成授权', 'error');
        return;
    }

    const btn = document.getElementById('getAntigravityCredsBtn');
    btn.disabled = true;
    btn.textContent = '等待OAuth回调中...';

    try {
        showStatus('正在等待 Antigravity OAuth回调...', 'info');

        const response = await fetch('./auth/callback', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({ mode: 'antigravity' })
        });

        const data = await response.json();

        if (response.ok) {
            document.getElementById('antigravityCredsContent').textContent = JSON.stringify(data.credentials, null, 2);
            document.getElementById('antigravityCredsSection').classList.remove('hidden');
            AppState.antigravityAuthInProgress = false;
            showStatus(`✅ Antigravity 认证成功！文件已保存到: ${data.file_path}`, 'success');
        } else {
            showStatus(`❌ 错误: ${data.error || data.detail || '获取认证文件失败'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = '获取 Antigravity 凭证';
    }
}

function downloadAntigravityCredentials() {
    const content = document.getElementById('antigravityCredsContent').textContent;
    const blob = new Blob([content], { type: 'application/json' });
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `antigravity-credential-${Date.now()}.json`;
    a.click();
    window.URL.revokeObjectURL(url);
}

// Refresh Token 直接导入 Antigravity 账号
// 导入面板的代理地址是下拉框，与配置管理联动：
// 默认跟随配置管理的全局代理；可选择配置管理中维护的代理组；也可切到自定义地址手动输入。
async function syncAntigravityRefreshTokenProxy() {
    const select = document.getElementById('antigravityRefreshTokenProxySelect');
    if (!select) return;

    if (!AppState.currentConfig || !Object.keys(AppState.currentConfig).length) {
        try {
            const response = await fetch('./config/get', { headers: getAuthHeaders() });
            const data = await response.json();
            if (response.ok) AppState.currentConfig = data.config;
        } catch (error) {
            // 拉取失败时保持现有选项，不影响导入
        }
    }
    if (!AppState.proxyGroupsLoaded) {
        try {
            const response = await fetch('./proxy-groups', { headers: getAuthHeaders() });
            const data = await response.json();
            if (response.ok) {
                AppState.proxyGroups = data.items || [];
                AppState.proxyGroupsLoaded = true;
                renderProxyGroups();
                return; // renderProxyGroups 会回调本函数完成渲染
            }
        } catch (error) {
            // 代理组拉取失败时仅展示全局代理/自定义选项
        }
    }

    const configuredProxy = (AppState.currentConfig && AppState.currentConfig.proxy) || '';
    const currentValue = select.value;
    const groupOptions = (AppState.proxyGroups || []).map(group =>
        `<option value="group:${group.id}">代理组：${escapeHtml(group.name)} (${group.enabled_node_count || 0}/${group.node_count || 0} 可用节点)</option>`
    ).join('');
    select.innerHTML =
        `<option value="">${configuredProxy ? `跟随全局代理：${escapeHtml(configuredProxy)}` : '跟随全局代理（配置管理未配置，直连）'}</option>` +
        groupOptions +
        '<option value="custom">自定义代理地址</option>';
    // 保留用户已选项（选项仍存在时）
    if ([...select.options].some(option => option.value === currentValue)) {
        select.value = currentValue;
    }
    onAntigravityRefreshTokenProxyModeChange();
}

function onAntigravityRefreshTokenProxyModeChange() {
    const select = document.getElementById('antigravityRefreshTokenProxySelect');
    const customGroup = document.getElementById('antigravityRefreshTokenCustomProxyGroup');
    if (!select || !customGroup) return;
    customGroup.style.display = select.value === 'custom' ? 'block' : 'none';
}

// 多行输入：每行一个 refresh_token；同时兼容 JSON 数组 / 单个 JSON 对象 /
// 逐行 JSON（NDJSON）/ 逗号或分号分隔。空行、注释行、重复项和字段名会被跳过。
function parseAntigravityRefreshTokens(text) {
    const isPlaceholder = token =>
        /^(refresh_token|access_token|token|rt)$/i.test(token) ||
        /^[xX*.\-…·]+$/.test(token) ||
        /^<[^<>]*>$/.test(token) ||
        /(?:…|\.\.\.)$/.test(token);

    const collected = [];
    const push = value => {
        if (typeof value !== 'string') return;
        const token = value.trim();
        if (!token || isPlaceholder(token)) return;
        collected.push(token);
    };
    const pushEntry = entry => {
        if (typeof entry === 'string') push(entry);
        else if (entry && typeof entry === 'object') push(entry.refresh_token);
        else throw new Error('凭证 JSON 的每一项需要是 refresh_token 字符串或带 refresh_token 字段的对象');
    };
    const pushParsed = parsed => {
        (Array.isArray(parsed) ? parsed : [parsed]).forEach(pushEntry);
    };

    const trimmed = String(text || '').trim();
    if (!trimmed) throw new Error('请粘贴 refresh_token，每行一个');

    let wholeParsed = false;
    if (['{', '[', '"'].includes(trimmed[0])) {
        try {
            pushParsed(JSON.parse(trimmed));
            wholeParsed = true;
        } catch (error) {
            if (!(error instanceof SyntaxError)) throw error;
        }
    }

    if (!wholeParsed) {
        trimmed.split(/\r?\n/).forEach((line, index) => {
            const row = line.trim();
            if (!row || row.startsWith('#')) return;
            if (['{', '[', '"'].includes(row[0])) {
                let parsed;
                try {
                    parsed = JSON.parse(row);
                } catch (error) {
                    throw new Error(`第 ${index + 1} 行不是有效的 JSON`);
                }
                pushParsed(parsed);
                return;
            }
            row.split(/[\s,;，；]+/).forEach(push);
        });
    }

    const tokens = [...new Set(collected)];
    if (!tokens.length) throw new Error('未识别到 refresh_token，请检查粘贴内容');
    if (tokens.length > 100) throw new Error(`每次可导入 1 至 100 条凭证，当前 ${tokens.length} 条`);
    return tokens;
}

// 输入框实时反馈：识别到的条数直接显示在输入框下方，导入按钮也带上条数。
function updateAntigravityRefreshTokenInputState() {
    const input = document.getElementById('antigravityRefreshTokenInput');
    const hint = document.getElementById('antigravityRefreshTokenCount');
    const button = document.getElementById('antigravityImportBtn');
    if (!input || !hint) return;

    if (!input.value.trim()) {
        hint.textContent = '每行一个 refresh_token，也支持粘贴凭证 JSON';
        hint.style.color = '#666';
        if (button) button.textContent = '导入凭证';
        return;
    }

    try {
        const tokens = parseAntigravityRefreshTokens(input.value);
        hint.textContent = `已识别 ${tokens.length} 条凭证`;
        hint.style.color = '#0a7d32';
        if (button) button.textContent = `导入 ${tokens.length} 条凭证`;
    } catch (error) {
        hint.textContent = error.message;
        hint.style.color = '#c62828';
        if (button) button.textContent = '导入凭证';
    }
}

async function importAntigravityByRefreshToken() {
    const input = document.getElementById('antigravityRefreshTokenInput');
    const button = document.getElementById('antigravityImportBtn');
    const proxySelect = document.getElementById('antigravityRefreshTokenProxySelect');
    const proxyInput = document.getElementById('antigravityRefreshTokenProxyInput');
    if (button.disabled) return;
    if (!input.value.trim()) {
        showStatus('请粘贴 refresh_token，每行一个', 'error');
        return;
    }

    let tokens;
    try {
        tokens = parseAntigravityRefreshTokens(input.value);
    } catch (error) {
        showStatus(error.message, 'error');
        return;
    }
    const controls = [button, input, proxySelect, proxyInput];
    controls.forEach(control => { control.disabled = true; });
    try {
        const result = await requestAntigravityImport('./auth/refresh-import-batches', {
            method: 'POST',
            body: JSON.stringify({
                ...antigravityImportNetwork(proxySelect.value, proxyInput.value),
                refresh_tokens: tokens
            })
        });
        input.value = '';
        proxyInput.value = '';
        updateAntigravityRefreshTokenInputState();
        sessionStorage.setItem('antigravityImportBatch', result.batch_id);
        showStatus(`已提交 ${tokens.length} 条凭证到导入队列`, 'success');
        await refreshAntigravityImportProgress({ reloadBatches: true });
    } catch (error) {
        showStatus(error.message, 'error');
    } finally {
        controls.forEach(control => { control.disabled = false; });
    }
}

function antigravityImportNetwork(value, proxyUrl) {
    if (value.startsWith('group:')) {
        return { proxy_mode: 'group', proxy_group_id: Number(value.slice(6)) };
    }
    if (value === 'custom') {
        return { proxy_mode: 'custom', proxy_url: proxyUrl.trim() || null };
    }
    return { proxy_mode: 'inherit' };
}

async function requestAntigravityImport(url, options = {}) {
    const response = await fetch(url, { ...options, headers: getAuthHeaders() });
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '导入请求失败');
    return data;
}

let antigravityImportProgressTimer;
let antigravityImportProgressVersion = 0;
let antigravityImportProgressRequests = 0;

function startAntigravityImportProgress() {
    stopAntigravityImportProgress();
    refreshAntigravityImportProgress({ reloadBatches: true });
    antigravityImportProgressTimer = setInterval(() => {
        if (!antigravityImportProgressRequests) refreshAntigravityImportProgress();
    }, 4000);
}

function stopAntigravityImportProgress() {
    clearInterval(antigravityImportProgressTimer);
    antigravityImportProgressVersion++;
}

async function refreshAntigravityImportProgress({ reloadBatches = false } = {}) {
    const select = document.getElementById('antigravityImportBatch');
    const results = document.getElementById('antigravityImportResults');
    const history = document.getElementById('antigravityImportHistory');
    if (!select) return;
    const version = ++antigravityImportProgressVersion;
    antigravityImportProgressRequests++;
    try {
        if (reloadBatches || !select.options.length) {
            const { batches } = await requestAntigravityImport('./auth/refresh-import-batches');
            if (version !== antigravityImportProgressVersion) return;
            const selected = sessionStorage.getItem('antigravityImportBatch');
            select.replaceChildren(...batches.map(batch => new Option(
                `${new Date(batch.created_at * 1000).toLocaleString()} · ${batch.total} 条 · ${batch.batch_id.slice(0, 6)}`,
                batch.batch_id
            )));
            if (selected && batches.some(batch => batch.batch_id === selected)) select.value = selected;
        }
        history.hidden = !select.value;
        if (!select.value) return;
        sessionStorage.setItem('antigravityImportBatch', select.value);
        const { items } = await requestAntigravityImport(`./auth/refresh-import-batches/${encodeURIComponent(select.value)}`);
        if (version !== antigravityImportProgressVersion) return;
        const snapshot = JSON.stringify(items);
        if (results.dataset.snapshot !== snapshot) {
            results.replaceChildren(...items.map(renderAntigravityImportItem));
            results.dataset.snapshot = snapshot;
        }
    } catch (error) {
        if (reloadBatches && version === antigravityImportProgressVersion) showStatus(error.message, 'error');
    } finally {
        antigravityImportProgressRequests--;
    }
}

function renderAntigravityImportItem(item) {
    const statuses = {
        queued: '已排队',
        running: '检查并导入中…',
        disabled: '已禁用',
        failed: '失败',
        imported: '已导入'
    };
    const row = document.createElement('li');
    row.textContent = [statuses[item.status], item.message, item.email || item.file_path, item.egress_ip]
        .filter(Boolean).join(' · ');
    if (item.status === 'disabled') {
        const enable = document.createElement('button');
        enable.type = 'button';
        enable.textContent = '检查并启用';
        enable.addEventListener('click', async () => {
            enable.disabled = true;
            try {
                await requestAntigravityImport(`./auth/refresh-import-items/${item.id}/enable`, { method: 'POST' });
                await refreshAntigravityImportProgress();
            } catch (error) {
                showStatus(error.message, 'error');
            } finally {
                enable.disabled = false;
            }
        });
        row.append(' ', enable);
    }
    if (['queued', 'disabled', 'failed'].includes(item.status)) {
        const edit = document.createElement('button');
        edit.type = 'button';
        edit.textContent = '编辑';
        edit.addEventListener('click', () => editAntigravityImportItem(item));
        row.append(' ', edit);
    }
    return row;
}

async function editAntigravityImportItem(item) {
    const dialog = document.getElementById('antigravityImportEditDialog');
    const form = dialog.querySelector('form');
    const proxySelect = form.elements.proxy_mode;
    await syncAntigravityRefreshTokenProxy();
    if (dialog.open) return;
    form.reset();
    const importProxy = document.getElementById('antigravityRefreshTokenProxySelect');
    proxySelect.replaceChildren(...Array.from(importProxy.options, option => option.cloneNode(true)));
    const mode = item.proxy_group_id ? `group:${item.proxy_group_id}` : item.has_custom_proxy ? 'custom' : '';
    if (mode.startsWith('group:') && !Array.from(proxySelect.options).some(option => option.value === mode)) {
        proxySelect.add(new Option(`代理组 ${item.proxy_group_id}（不可用）`, mode));
    }
    proxySelect.value = mode;
    const proxyField = form.elements.proxy_url;
    const syncFields = () => { proxyField.parentElement.hidden = proxySelect.value !== 'custom'; };
    proxySelect.onchange = syncFields;
    syncFields();
    const feedback = form.querySelector('[role="status"]');
    feedback.textContent = '';
    form.onsubmit = async event => {
        event.preventDefault();
        const save = form.querySelector('[type="submit"]');
        save.disabled = true;
        try {
            await requestAntigravityImport(`./auth/refresh-import-items/${item.id}`, {
                method: 'PATCH',
                body: JSON.stringify({
                    ...antigravityImportNetwork(proxySelect.value, proxyField.value),
                    refresh_token: form.elements.refresh_token.value.trim() || null
                })
            });
            dialog.close();
            await refreshAntigravityImportProgress();
        } catch (error) {
            feedback.textContent = error.message;
        } finally {
            save.disabled = false;
        }
    };
    dialog.onclose = () => form.reset();
    dialog.showModal();
}

// =====================================================================
// 回调URL处理
// =====================================================================
function toggleProjectIdSection() {
    const section = document.getElementById('projectIdSection');
    const icon = document.getElementById('projectIdToggleIcon');

    if (section.style.display === 'none') {
        section.style.display = 'block';
        icon.style.transform = 'rotate(90deg)';
        icon.textContent = '▼';
    } else {
        section.style.display = 'none';
        icon.style.transform = 'rotate(0deg)';
        icon.textContent = '▶';
    }
}

function toggleCallbackUrlSection() {
    const section = document.getElementById('callbackUrlSection');
    const icon = document.getElementById('callbackUrlToggleIcon');

    if (section.style.display === 'none') {
        section.style.display = 'block';
        icon.style.transform = 'rotate(180deg)';
        icon.textContent = '▲';
    } else {
        section.style.display = 'none';
        icon.style.transform = 'rotate(0deg)';
        icon.textContent = '▼';
    }
}

function toggleAntigravityCallbackUrlSection() {
    const section = document.getElementById('antigravityCallbackUrlSection');
    const icon = document.getElementById('antigravityCallbackUrlToggleIcon');

    if (section.style.display === 'none') {
        section.style.display = 'block';
        icon.style.transform = 'rotate(180deg)';
        icon.textContent = '▲';
    } else {
        section.style.display = 'none';
        icon.style.transform = 'rotate(0deg)';
        icon.textContent = '▼';
    }
}

async function processCallbackUrl() {
    const callbackUrl = document.getElementById('callbackUrlInput').value.trim();

    if (!callbackUrl) {
        showStatus('请输入回调URL', 'error');
        return;
    }

    if (!callbackUrl.startsWith('http://') && !callbackUrl.startsWith('https://')) {
        showStatus('请输入有效的URL（以http://或https://开头）', 'error');
        return;
    }

    if (!callbackUrl.includes('code=') || !callbackUrl.includes('state=')) {
        showStatus('❌ 这不是有效的回调URL！请确保：\n1. 已完成Google OAuth授权\n2. 复制的是浏览器地址栏的完整URL\n3. URL包含code和state参数', 'error');
        return;
    }

    showStatus('正在从回调URL获取凭证...', 'info');

    try {
        const projectId = document.getElementById('projectId')?.value.trim() || null;

        const response = await fetch('./auth/callback-url', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({ callback_url: callbackUrl, project_id: projectId })
        });

        const result = await response.json();

        if (result.credentials) {
            showStatus(result.message || '从回调URL获取凭证成功！', 'success');
            document.getElementById('credentialsContent').innerHTML = '<pre>' + JSON.stringify(result.credentials, null, 2) + '</pre>';
            document.getElementById('credentialsSection').classList.remove('hidden');
        } else if (result.requires_manual_project_id) {
            showStatus('需要手动指定项目ID，请在高级选项中填入Google Cloud项目ID后重试', 'error');
        } else if (result.requires_project_selection) {
            let msg = '<br><strong>可用项目：</strong><br>';
            result.available_projects.forEach(p => {
                msg += `• ${p.name} (ID: ${p.project_id})<br>`;
            });
            showStatus('检测到多个项目，请在高级选项中指定项目ID：' + msg, 'error');
        } else {
            showStatus(result.error || '从回调URL获取凭证失败', 'error');
        }

        document.getElementById('callbackUrlInput').value = '';
    } catch (error) {
        showStatus(`从回调URL获取凭证失败: ${error.message}`, 'error');
    }
}

async function processAntigravityCallbackUrl() {
    const callbackUrl = document.getElementById('antigravityCallbackUrlInput').value.trim();

    if (!callbackUrl) {
        showStatus('请输入回调URL', 'error');
        return;
    }

    if (!callbackUrl.startsWith('http://') && !callbackUrl.startsWith('https://')) {
        showStatus('请输入有效的URL（以http://或https://开头）', 'error');
        return;
    }

    if (!callbackUrl.includes('code=') || !callbackUrl.includes('state=')) {
        showStatus('❌ 这不是有效的回调URL！请确保包含code和state参数', 'error');
        return;
    }

    showStatus('正在从回调URL获取 Antigravity 凭证...', 'info');

    try {
        const response = await fetch('./auth/callback-url', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({ callback_url: callbackUrl, mode: 'antigravity' })
        });

        const result = await response.json();

        if (result.credentials) {
            showStatus(result.message || '从回调URL获取 Antigravity 凭证成功！', 'success');
            document.getElementById('antigravityCredsContent').textContent = JSON.stringify(result.credentials, null, 2);
            document.getElementById('antigravityCredsSection').classList.remove('hidden');
        } else {
            showStatus(result.error || '从回调URL获取 Antigravity 凭证失败', 'error');
        }

        document.getElementById('antigravityCallbackUrlInput').value = '';
    } catch (error) {
        showStatus(`从回调URL获取 Antigravity 凭证失败: ${error.message}`, 'error');
    }
}

// =====================================================================
// 全局兼容函数（供HTML调用）
// =====================================================================
// 普通凭证管理
function refreshCredsStatus() { AppState.creds.refresh(); }
function applyStatusFilter() { AppState.creds.applyStatusFilter(); }
function changePage(direction) { AppState.creds.changePage(direction); }
function changePageSize() { AppState.creds.changePageSize(); }
function toggleFileSelection(filename) {
    if (AppState.creds.selectedFiles.has(filename)) {
        AppState.creds.selectedFiles.delete(filename);
    } else {
        AppState.creds.selectedFiles.add(filename);
    }
    AppState.creds.updateBatchControls();
}
function toggleSelectAll() {
    const checkbox = document.getElementById('selectAllCheckbox');
    const checkboxes = document.querySelectorAll('.file-checkbox');

    if (checkbox.checked) {
        checkboxes.forEach(cb => AppState.creds.selectedFiles.add(cb.getAttribute('data-filename')));
    } else {
        AppState.creds.selectedFiles.clear();
    }
    checkboxes.forEach(cb => cb.checked = checkbox.checked);
    AppState.creds.updateBatchControls();
}
function batchAction(action) { AppState.creds.batchAction(action); }
function downloadCred(filename) {
    fetch(`./creds/download/${filename}`, { headers: { 'Authorization': `Bearer ${AppState.authToken}` } })
        .then(r => r.ok ? r.blob() : Promise.reject())
        .then(blob => {
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            a.click();
            window.URL.revokeObjectURL(url);
            showStatus(`已下载文件: ${filename}`, 'success');
        })
        .catch(() => showStatus(`下载失败: ${filename}`, 'error'));
}
async function downloadAllCreds() {
    try {
        const response = await fetch('./creds/download-all', {
            headers: { 'Authorization': `Bearer ${AppState.authToken}` }
        });
        if (response.ok) {
            const blob = await response.blob();
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = 'credentials.zip';
            a.click();
            window.URL.revokeObjectURL(url);
            showStatus('已下载所有凭证文件', 'success');
        }
    } catch (error) {
        showStatus(`打包下载失败: ${error.message}`, 'error');
    }
}

// Antigravity凭证管理
function refreshAntigravityCredsList() { AppState.antigravityCreds.refresh(); }

// ==================== 调用监控（账号 / API Key / 实时 三视图） ====================

const callMonitorState = {
    view: 'account',        // account | key | realtime
    range: 'recent',        // recent | today | 7d | 30d | all
    failedOnly: false,
    mask: true,
    autoRefresh: true,
    page: 1,
    pageSize: 20,
    lastData: null,
    pendingRequest: null,
    historyBuilding: false,
    expandedKeys: new Set(), // key 视图里已展开的密钥（API Key ID）
};

function _cmEscape(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
}

// 脱敏：保留首尾少量字符，中间打码
// 长标识（API Key / 账号文件名）保留前 8 后 4，避免多个账号被打码成同一个名字
function _cmMask(value, escape = _cmEscape) {
    const s = String(value ?? '');
    if (!s) return '-';
    if (!callMonitorState.mask) return escape(s);
    if (s === 'env') return 'env（默认密钥）';
    if (s.length <= 6) return escape(s[0] + '****');
    if (s.length <= 16) return escape(s.slice(0, 4) + '****' + s.slice(-3));
    return escape(s.slice(0, 8) + '****' + s.slice(-4));
}

function _cmFormatTime(ts) {
    if (!ts) return '-';
    const d = new Date(ts * 1000);
    const pad = n => String(n).padStart(2, '0');
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function _cmFormatLatency(seconds) {
    if (seconds === null || seconds === undefined || seconds <= 0) return '-';
    if (seconds < 1) return `${Math.round(seconds * 1000)}ms`;
    return `${seconds.toFixed(2)}s`;
}

function _cmAttempts(row) {
    const attempts = Number(row?.timing_details?.attempts);
    // 1 表示没有重试；历史记录没有这个键，也不应显示成 ×0。
    return Number.isFinite(attempts) && attempts >= 2 ? attempts : 0;
}

function _cmLatencyCell(row) {
    const measured = value => value !== null && value !== undefined
        && Number.isFinite(Number(value)) && Number(value) >= 0;
    const format = value => measured(value)
        ? (Number(value) < 1 ? `${(Number(value) * 1000).toFixed(2)}ms` : _cmFormatLatency(Number(value))) : '未采集';
    const hasTotal = measured(row.response_total_seconds);
    const visible = format(row.response_total_seconds);
    const attempts = _cmAttempts(row);
    const tip = [
        `总耗时 ${visible}`,
        `上游 ${format(row.upstream_response_seconds)}`,
        `下游发送 ${format(row.downstream_send_seconds)}`,
        `上游首字节 ${format(row.upstream_first_byte_seconds)}`,
        `响应等待 ${format(row.downstream_first_byte_seconds)}`,
    ];
    if (attempts) {
        tip.push(`上游尝试 ${attempts} 次（同一请求内重试/换号，仅保留最终结果）`);
    }
    const stages = row.timing_details?.stages;
    if (stages) {
        const {first_upstream_send: first, last_upstream_send: last, last_upstream_data: end} = stages;
        const firstByte = row.downstream_first_byte_seconds;
        if (Number.isFinite(first) && first >= 0) {
            tip.push(`首次调用上游前 ${format(first)}`);
            // Single attempts stamp first/last separately; ignore sub-millisecond jitter.
            if (Number.isFinite(last) && last - first >= 0.001) {
                tip.push(`首次至末次上游发起 ${format(last - first)}`);
            }
        }
        // Stream chunks may continue arriving after the first downstream body.
        if (Number.isFinite(last) && Number.isFinite(end) && last >= 0 && end >= last
                && measured(row.upstream_response_seconds) && measured(firstByte) && firstByte >= end) {
            tip.push(`上游末包至下游首包 ${format(firstByte - end)}`);
        }
    }
    const ingress = row.timing_details?.ingress;
    if (ingress) {
        if (measured(ingress.body_receive_seconds)) {
            tip.push(`请求体首字节至末字节 ${format(ingress.body_receive_seconds)}`);
        }
        if (measured(ingress.event_loop_lag_max_seconds)) {
            tip.push(`事件循环最大延迟 ${format(ingress.event_loop_lag_max_seconds)}`);
        }
    }
    const phases = row.timing_details?.phase_ms || {};
    for (const [key, label] of [
        ['credential_save_pg_pool', '凭证保存等连接'], ['credential_save_pg_sql', '凭证保存 SQL'],
        ['model_stats_pg_pool', '模型统计等连接'], ['model_stats_pg_sql', '模型统计 SQL'],
        ['billing_price_lookup', '计费取价'],
        ['billing_pg_pool', '计费等连接'], ['billing_pg_sql', '计费 SQL'],
    ]) {
        if (measured(phases[key])) tip.push(`${label} ${format(phases[key] / 1000)}`);
    }
    if (row.timing_id && Object.keys(phases).length) tip.push(`timing_id ${row.timing_id}`);
    if (!hasTotal) tip.push(`总耗时未采集；网关耗时参考 ${format(row.gateway_seconds)}`);
    return _cmTooltipTrigger(_cmEscape(visible), tip, `总耗时 ${visible}${attempts ? `，上游尝试 ${attempts} 次` : ""}，查看耗时明细`);
}

function _cmTooltipTrigger(contentHtml, lines, ariaLabel, multiline = false) {
    return `<button type="button" class="cm-latency-trigger" data-latency-tip="${_cmEscape(lines.join('\n'))}"${multiline ? ' data-tip-multiline' : ''}
        onmouseenter="showCallMonitorLatency(this)" onfocus="showCallMonitorLatency(this)"
        onclick="showCallMonitorLatency(this)" aria-label="${_cmEscape(ariaLabel)}">${contentHtml}</button>`;
}

let callMonitorLatencyTooltip = null;

function closeCallMonitorLatency() {
    callMonitorLatencyTooltip?.close();
}

function showCallMonitorLatency(trigger) {
    if (callMonitorLatencyTooltip?.trigger === trigger) return;
    closeCallMonitorLatency();
    const tooltip = document.createElement('div');
    tooltip.id = 'cmLatencyTooltip';
    tooltip.className = 'cm-latency-tooltip';
    tooltip.setAttribute('role', 'tooltip');
    const body = document.createElement('div');
    body.className = 'cm-latency-tooltip-body';
    const multiline = trigger.dataset.tipMultiline !== undefined;
    if (multiline) body.classList.add('cm-retry-tooltip-body');
    trigger.dataset.latencyTip.split('\n').forEach((text, index) => {
        if (index && !multiline) body.append(' · ');
        const metric = document.createElement('span');
        metric.textContent = text;
        body.append(metric);
    });
    tooltip.append(body);
    // 放在 body 下，避免被表格的横向滚动容器裁切。
    document.body.append(tooltip);
    trigger.setAttribute('aria-describedby', tooltip.id);

    const position = () => {
        const rect = trigger.getBoundingClientRect();
        const gap = 8;
        const margin = 12;
        const width = document.documentElement.clientWidth;
        const height = document.documentElement.clientHeight;
        if (rect.bottom <= 0 || rect.top >= height || rect.right <= 0 || rect.left >= width) {
            closeCallMonitorLatency();
            return;
        }
        const box = tooltip.getBoundingClientRect();
        let left = rect.left;
        let top = rect.bottom + gap + box.height <= height - margin
            ? rect.bottom + gap : rect.top - gap - box.height;
        // 优先放在耗时列旁，避免挡住相邻行的耗时，便于连续查看。
        if (rect.right + gap + box.width <= width - margin) {
            left = rect.right + gap;
            top = rect.top;
        } else if (rect.left - gap - box.width >= margin) {
            left = rect.left - gap - box.width;
            top = rect.top;
        }
        tooltip.style.left = `${Math.max(margin, Math.min(left, width - box.width - margin))}px`;
        tooltip.style.top = `${Math.max(margin, Math.min(top, height - box.height - margin))}px`;
    };

    const events = new AbortController();
    const options = { signal: events.signal };
    let leaveTimer;
    const close = () => {
        clearTimeout(leaveTimer);
        events.abort();
        trigger.removeAttribute('aria-describedby');
        tooltip.remove();
        callMonitorLatencyTooltip = null;
    };
    const scheduleClose = () => {
        clearTimeout(leaveTimer);
        leaveTimer = setTimeout(() => {
            if (document.activeElement !== trigger && !trigger.matches(':hover') && !tooltip.matches(':hover')) close();
        }, 150);
    };
    callMonitorLatencyTooltip = { trigger, close };
    position();
    trigger.addEventListener('mouseleave', scheduleClose, options);
    trigger.addEventListener('blur', scheduleClose, options);
    tooltip.addEventListener('mouseenter', () => clearTimeout(leaveTimer), options);
    tooltip.addEventListener('mouseleave', scheduleClose, options);
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape') close();
    }, options);
    document.addEventListener('pointerdown', event => {
        if (!trigger.contains(event.target) && !tooltip.contains(event.target)) close();
    }, options);
    window.addEventListener('resize', close, options);
    window.addEventListener('scroll', event => {
        if (!tooltip.contains(event.target)) position();
    }, { ...options, capture: true });
}

function _cmFormatTokens(value) {
    const n = Number(value || 0);
    return n.toLocaleString('en-US');
}

function _cmFormatCost(cost, currency) {
    const n = Number(cost || 0);
    const symbol = (currency === 'USD') ? '$' : '¥';
    if (!n) return `${symbol}0`;
    let text = n.toFixed(6).replace(/0+$/, '').replace(/\.$/, '');
    return `${symbol}${text}`;
}

function _cmTaskLabel(taskType) {
    return ({ image: '生图', chat: '对话', embedding: '嵌入' })[taskType] || (taskType || '对话');
}

function _cmRateLimitText(attribution) {
    const source = { gateway: '网关', upstream: '上游' }[attribution?.source];
    if (!source) return { label: '来源未知', detail: '此记录缺少可确认的 429 来源' };
    const reasons = {
        account_usage_limit: '账号用量', capacity_busy: '账号并发', warmup_capacity: '养号限流',
        usage_store_unavailable: '用量检查不可用', account_pool_unavailable: '号池不可用', api_key_quota: '密钥额度', api_key_rate_limit: '密钥分时限流',
        quota_exhausted: '配额耗尽', credits_exhausted: 'Credit 余额不足', model_capacity: '模型容量',
    };
    const rules = {
        requests_per_minute: '每分钟请求次数', requests_per_hour: '每小时请求次数',
        generated_tokens_per_minute: '每分钟生成 Token', generated_tokens_per_hour: '每小时生成 Token',
    };
    const label = attribution.source === 'gateway' && attribution.reason === 'account_usage_limit'
        ? '系统主动拦截 · 账号用量达限'
        : `${source} · ${reasons[attribution.reason] || '限流'}`;
    const matched = Array.isArray(attribution.rules)
        ? attribution.rules.map(rule => rules[rule]).filter(Boolean)
        : [];
    const recovery = attribution.reset_at ? ` · ${_cmFormatTime(attribution.reset_at)} 恢复` : '';
    return { label: `${label}${recovery}`, detail: matched.length ? `${label} · ${matched.join('、')}达限${recovery}` : `${label}${recovery}` };
}

function _cmStatusCodeChip(code, rateLimit) {
    if (code === null || code === undefined) return '<span class="cm-code cm-code-muted">-</span>';
    const cls = code < 300 ? 'cm-code-ok' : code < 500 ? 'cm-code-warn' : 'cm-code-fail';
    const chip = `<span class="cm-code ${cls}">${_cmEscape(code)}</span>`;
    if (Number(code) !== 429 || rateLimit === undefined) return chip;
    const { label, detail } = _cmRateLimitText(rateLimit);
    return `${chip}<span class="cm-rate-limit-source" title="${_cmEscape(detail)}">${_cmEscape(label)}</span>`;
}

function _cmRateCell(rate) {
    if (rate === null || rate === undefined) return '<td>-</td>';
    const cls = rate >= 95 ? 'cm-rate-ok' : rate >= 80 ? 'cm-rate-warn' : 'cm-rate-fail';
    return `<td class="${cls}" style="font-weight:600;">${rate}%</td>`;
}

// 密钥视图：展开 / 收起某个密钥下的账号明细
function toggleCallMonitorKey(apiKeyId) {
    const key = String(apiKeyId || '');
    if (!key) return;
    if (callMonitorState.expandedKeys.has(key)) {
        callMonitorState.expandedKeys.delete(key);
    } else {
        callMonitorState.expandedKeys.add(key);
    }
    renderCallMonitor();
}

function setCallMonitorExpandAll(expand) {
    const data = callMonitorState.lastData;
    const groups = data ? _cmKeyGroups(data.rows || []) : [];
    callMonitorState.expandedKeys = new Set(expand ? groups.map(group => group.key) : []);
    renderCallMonitor();
}

function setCallMonitorView(view) {
    if (callMonitorState.view === view) return;
    callMonitorState.view = view;
    callMonitorState.page = 1;
    loadCallMonitor();
}

function onCallMonitorRangeChange(select) {
    callMonitorState.range = select.value || 'recent';
    callMonitorState.page = 1;
    loadCallMonitor();
}

function toggleCallMonitorMask() {
    callMonitorState.mask = !callMonitorState.mask;
    document.getElementById('cmTelemetryDialog')?.close();
    document.getElementById('cmRequestContentDialog')?.close();
    renderCallMonitor(); // 脱敏是纯前端渲染，直接用缓存数据重绘
}

function toggleCallMonitorFailedOnly() {
    callMonitorState.failedOnly = !callMonitorState.failedOnly;
    callMonitorState.page = 1;
    loadCallMonitor();
}

// 当前视图的总页数：实时视图用服务端 total_pages，聚合视图按缓存行数折算
function _cmTotalPages() {
    const data = callMonitorState.lastData;
    if (!data) return 1;
    if (callMonitorState.view === 'realtime') {
        return Math.max(1, parseInt(data.total_pages, 10) || 1);
    }
    if (callMonitorState.view === 'key') {
        return Math.max(1, Math.ceil(_cmKeyGroups(data.rows || []).length / callMonitorState.pageSize));
    }
    return Math.max(1, Math.ceil((data.rows || []).length / callMonitorState.pageSize));
}

function setCallMonitorPage(page) {
    const totalPages = _cmTotalPages();
    const next = Math.min(Math.max(1, parseInt(page, 10) || 1), totalPages);
    if (next === callMonitorState.page) return;
    callMonitorState.page = next;
    if (callMonitorState.view === 'realtime') {
        loadCallMonitor();
    } else {
        renderCallMonitor(); // 聚合视图是前端分页，直接重绘
    }
}

function onCallMonitorPageSizeChange(select) {
    callMonitorState.pageSize = parseInt(select.value, 10) || 20;
    callMonitorState.page = 1;
    if (callMonitorState.view === 'realtime') {
        loadCallMonitor();
    } else {
        renderCallMonitor();
    }
}

function toggleCallMonitorHelp() {
    const help = document.getElementById('cmHelp');
    if (help) help.classList.toggle('hidden');
}

async function loadCallMonitor(options = {}) {
    const { silent = false } = options;
    const content = document.getElementById('callMonitorContent');
    if (!content) return;
    const params = new URLSearchParams({
        range: callMonitorState.range,
        failed_only: callMonitorState.failedOnly ? 'true' : 'false',
    });
    let url;
    if (callMonitorState.view === 'realtime') {
        params.set('page', String(callMonitorState.page));
        params.set('page_size', String(callMonitorState.pageSize));
        url = `./call-monitor/realtime?${params}`;
    } else {
        params.set('view', callMonitorState.view);
        url = `./call-monitor/overview?${params}`;
    }
    const previous = callMonitorState.pendingRequest;
    if (previous?.url === url) return;
    previous?.controller.abort();
    const retryingHistory = callMonitorState.historyBuilding;
    callMonitorState.historyBuilding = false;
    const request = { url, controller: new AbortController() };
    callMonitorState.pendingRequest = request;
    const timeout = setTimeout(() => request.controller.abort(), 30000);
    if (!silent && !callMonitorState.lastData) {
        content.innerHTML = '<div class="loading">正在加载调用监控数据...</div>';
    }
    try {
        const response = await fetch(url, {
            headers: getAuthHeaders(), signal: request.controller.signal,
        });
        const data = await response.json();
        if (callMonitorState.pendingRequest !== request) return;
        if (response.status === 503 && response.headers.get('X-Monitor-History') === 'building') {
            callMonitorState.historyBuilding = true;
            content.innerHTML = '<div class="loading">正在构建历史汇总，完成后自动加载…</div>';
            return;
        }
        if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
        callMonitorState.lastData = data;
        renderCallMonitor();
    } catch (error) {
        if (callMonitorState.pendingRequest !== request) return;
        if (!silent || retryingHistory || !callMonitorState.lastData) {
            closeCallMonitorLatency();
            const message = error.name === 'AbortError'
                ? '查询超时，请重试或缩短时间范围'
                : error.message;
            content.innerHTML = `<div class="status error">加载调用监控失败: ${_cmEscape(message)}</div>`;
        }
    } finally {
        clearTimeout(timeout);
        if (callMonitorState.pendingRequest === request) {
            callMonitorState.pendingRequest = null;
        }
    }
}

function _cmUpdateChrome(counters) {
    const set = (id, value) => {
        const el = document.getElementById(id);
        if (el) el.textContent = value;
    };
    set('cmCountAccount', counters.accounts ?? 0);
    set('cmCountKey', counters.keys ?? 0);
    set('cmCountRealtime', counters.realtime ?? 0);
    set('cmLogsCount', counters.logs ?? 0);
    set('cmFailedCount', counters.failed ?? 0);
    set('cmInflightCount', counters.inflight ?? '—');

    document.querySelectorAll('.cm-chip').forEach(chip => {
        chip.classList.toggle('active', chip.dataset.view === callMonitorState.view);
    });
    const maskBtn = document.getElementById('cmMaskBtn');
    if (maskBtn) maskBtn.classList.toggle('active', callMonitorState.mask);
    const failedBtn = document.getElementById('cmFailedBtn');
    if (failedBtn) failedBtn.classList.toggle('active', callMonitorState.failedOnly);
    const rangeSelect = document.getElementById('cmRange');
    if (rangeSelect && rangeSelect.value !== callMonitorState.range) {
        rangeSelect.value = callMonitorState.range;
    }
}

function _cmEmptyState() {
    return `<div class="cm-empty">
        <svg class="cm-empty-icon" viewBox="0 0 64 64" fill="none" aria-hidden="true">
            <path d="M12 26 L20 12 H44 L52 26 V46 C52 49.3 49.3 52 46 52 H18 C14.7 52 12 49.3 12 46 Z"
                stroke="#c0c4cc" stroke-width="2.5" fill="#f5f7fa"/>
            <path d="M12 26 H24 C24 31 27.4 34 32 34 C36.6 34 40 31 40 26 H52"
                stroke="#c0c4cc" stroke-width="2.5"/>
        </svg>
        <div class="cm-empty-text">当前筛选范围内暂无可展示的调用数据。</div>
        <button type="button" class="cm-empty-help" onclick="toggleCallMonitorHelp()">为什么没有数据？&nbsp;›</button>
        <div id="cmHelp" class="cm-help hidden">
            <ul>
                <li>仅统计 <strong>Antigravity 渠道</strong>的逐请求调用（geminicli 聚合计数请见「调用统计」标签页）。</li>
                <li>逐条记录自本功能启用后开始采集，此前的历史不追溯。</li>
                <li>超过保留期（默认 30 天，可在「配置管理 → 调用监控」修改）的记录已被自动清理。</li>
                <li>检查右上角时间范围和「失败」筛选是否把数据过滤掉了。</li>
                <li>还没有客户端通过本网关发起过请求。</li>
            </ul>
        </div>
    </div>`;
}

// 模型格 = 一列说清「模型 / 协议 / 推理 / 服务」：
//   主行  模型名（降级或归一时是“请求模型 → 实际模型”）
//   次行  协议 · 传输 [· 非默认任务] [· 非默认服务]
// 次行只写偏离默认的差异：对话与 Antigravity 是绝大多数情况，不占字；生图/嵌入、
// GeminiCLI/Vertex 这类少数情况才补一个词。既不再单开一列，也不出现「对话 / antigravity」。
const CM_PROTOCOL_LABELS = {
    openai_chat: 'OpenAI Chat', openai_responses: 'OpenAI Responses', openai_images: 'OpenAI Images',
    anthropic: 'Anthropic', gemini: 'Gemini', unknown: '未知协议',
};
const CM_MODE_LABELS = { normal: '普通', fake_stream: '假流式', anti_truncation: '抗阻断' };
const CM_CHANNEL_LABELS = { antigravity: 'Antigravity', geminicli: 'GeminiCLI', vertex: 'Vertex' };
const CM_MODEL_HEADER_TIP = '左侧色条按任务类型着色：蓝=对话、琥珀=生图、青绿=嵌入；次行只写非默认的任务与上游，并按各自颜色标出。网关改投用细箭头串联，上游 modelVersion 的路由作为折线分支挂在执行模型下面';
const CM_MODEL_HEADER = `<th title="${CM_MODEL_HEADER_TIP}">模型 / 协议 / 服务</th>`;
// 聚合视图没有协议字段，列名只写模型与服务。
const CM_MODEL_SERVICE_HEADER = `<th title="${CM_MODEL_HEADER_TIP}">模型 / 服务</th>`;
// 只用作模型格左侧色条和次行差异词：对话蓝 / 生图琥珀 / 嵌入青绿；上游紫 / 红 / 天蓝。
const CM_TASK_HUES = { chat: 214, image: 32, embedding: 168 };
const CM_CHANNEL_HUES = { antigravity: 262, geminicli: 328, vertex: 199 };
const CM_SERVICE_UNKNOWN_HUE = 220;

function _cmServiceTask(row) {
    return (row?.task_type || row?.taskType || 'chat');
}

function _cmServiceChannel(row) {
    return (row?.channel || 'antigravity');
}

// 次行片段带一个来源标签，只有「非默认任务」「非默认上游」才着色；协议与传输保持中性灰。
function _cmModelMetaParts(row, { protocol = false } = {}) {
    const parts = [];
    const task = _cmServiceTask(row);
    if (task !== 'chat') parts.push({ text: _cmTaskLabel(task), tone: 'task' });
    if (protocol) {
        const info = row.timing_details?.request || row.request_info || {};
        const proto = info.protocol || 'unknown';
        parts.push({ text: CM_PROTOCOL_LABELS[proto] || proto });
        if (info.transport) parts.push({ text: info.transport === 'stream' ? '流式' : '非流式' });
        if (info.mode && info.mode !== 'normal') parts.push({ text: CM_MODE_LABELS[info.mode] || info.mode });
    }
    const channel = _cmServiceChannel(row);
    if (channel !== 'antigravity') parts.push({ text: CM_CHANNEL_LABELS[channel] || channel, tone: 'channel' });
    return parts;
}

function _cmModelMetaHtml(row, { protocol = false } = {}) {
    const parts = _cmModelMetaParts(row, { protocol });
    if (!parts.length) return '';
    return `<div class="cm-model-meta">${parts.map(part =>
        `<span${part.tone ? ` class="cm-tone-${part.tone}"` : ''}>${_cmEscape(part.text)}</span>`).join('')}</div>`;
}

// 模型名主行 + 次行元信息；协议信息只在实时视图有，聚合视图不传 protocol。
// 左侧 2px 色条按任务类型着色（对话蓝 / 生图琥珀 / 嵌入青绿），整列扫视时生图请求会自己跳出来。
function _cmModelServiceCell(row, nameHtml, nameTip, { protocol = false } = {}) {
    const task = _cmServiceTask(row);
    const channel = _cmServiceChannel(row);
    const tip = `${_cmTaskLabel(task)} · ${CM_CHANNEL_LABELS[channel] || channel}`;
    const taskHue = CM_TASK_HUES[task] ?? CM_SERVICE_UNKNOWN_HUE;
    const channelHue = CM_CHANNEL_HUES[channel] ?? CM_SERVICE_UNKNOWN_HUE;
    return `<td class="cm-model-cell" style="--cm-task-hue:${taskHue};--cm-channel-hue:${channelHue}"
        title="${_cmEscape(tip)}">
        <div class="cm-model-name" title="${_cmEscape(nameTip)}">${nameHtml}</div>${_cmModelMetaHtml(row, { protocol })}</td>`;
}

// 模型单元格：网关改投用细箭头串联，上游路由用一条折线分支挂在执行模型下面。
// 结构上就区分了「谁改的」，不靠字符也不靠标签：
//   gemini-2.5-flash-lite → gemini-3.8-flash-low
//                           ╰ 上游 gemini-3.8-flash-n
// 悬停给网关每跳的原因（容量窗口/无可用账号/首字超时/容量 503）。
const CM_MODEL_HOP_LABELS = new Map([
    ['capacity_503', '容量 503'],
    ['transport_error', '上游连接失败'],
    ['local_admission', '账号准入失败'],
    ['retry_exhausted', '换号重试耗尽'],
    ['capacity_window', '容量窗口'],
    ['ttft_timeout', '首字超时'],
    ['no_credential', '无可用账号'],
]);

const CM_MODEL_ARROW_SVG =
    '<svg class="cm-chain-arrow" viewBox="0 0 12 12" width="12" height="12" aria-hidden="true">' +
    '<path d="M2.2 6h7.2M6.9 2.9 10.1 6l-3.2 3.1" fill="none" stroke="currentColor" ' +
    'stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"/></svg>';

function _cmModelCell(row) {
    const executed = row.model_name || '';
    const requested = (row.request_model || '').trim() || executed; // 历史记录无 request_model，回落到执行模型
    const upstream = (row.upstream_model || '').trim();
    const trace = (row.request_features || {}).model_fallback;
    const events = Array.isArray(trace?.events) ? trace.events : [];
    const fellBack = requested !== executed;
    const normalized = !!upstream && upstream !== executed;
    if (!fellBack && !normalized) {
        return _cmModelServiceCell(row, _cmEscape(executed) || '-', executed, { protocol: true });
    }
    const tips = [`原始请求: ${requested || '-'}`];
    const hops = [];
    let cursor = requested;
    for (const event of events) {
        const to = String(event?.to || '').trim();
        if (!to || to === cursor) continue;
        const reason = String(event?.reason || '');
        const reasonLabel = CM_MODEL_HOP_LABELS.get(reason);
        hops.push(to);
        tips.push(`网关改投: ${cursor} → ${to}${reasonLabel ? `（${reasonLabel}）` : ''}`);
        cursor = to;
    }
    if (fellBack && cursor !== executed) {
        hops.push(executed);
        tips.push(`网关执行: ${executed || '-'}（降级链切换后的实际请求模型）`);
        cursor = executed;
    }
    const models = [requested, ...hops];
    const head = models.slice(0, -1).map(model =>
        `<span class="cm-chain-model is-request">${_cmEscape(model) || '-'}</span>${CM_MODEL_ARROW_SVG}`
    ).join('');
    let tailHtml = _cmEscape(models[models.length - 1]) || '-';
    if (normalized) {
        tips.push(`上游物理: ${upstream}（上游 modelVersion，请求被归一到该物理模型）`);
        tailHtml += `<span class="cm-chain-branch" title="上游 modelVersion">` +
            `<span class="cm-chain-up-label">上游</span>` +
            `<span class="cm-chain-up-model">${_cmEscape(upstream)}</span></span>`;
    }
    const chain = `${head}<span class="cm-chain-tail">${tailHtml}</span>`;
    return _cmModelServiceCell(row, `<span class="cm-chain">${chain}</span>`, tips.join('\n'), { protocol: true });
}

// 密钥 → 账号视图：每个 key 下一行一个上游账号，模型列展示该账号主要命中的请求模型/上游物理模型
const CM_KEY_ACCOUNT_LIMIT = 50;
const CM_ACCOUNT_TIER_TITLE = '凭证库最近保存的档位，不是调用发生时的快照';
const CM_ACCOUNT_TIER_HEADER = `<th title="${CM_ACCOUNT_TIER_TITLE}">账号档位</th>`;
const CM_ACCOUNT_TIER_LABELS = new Map([['free', 'Free'], ['plus', 'Plus'], ['pro', 'Pro'], ['ultra', 'Ultra']]);

function _cmAccountTierCell(row) {
    return `<td>${CM_ACCOUNT_TIER_LABELS.get(row?.account_tier) || '—'}</td>`;
}

function _cmAccountTierBadge(tier) {
    const label = CM_ACCOUNT_TIER_LABELS.get(tier);
    if (!label) return '';
    return `<span class="cm-account-tier" data-tier="${tier}" title="${CM_ACCOUNT_TIER_TITLE}">${label}</span>`;
}

function _cmKeyModelHtml(row) {
    const model = String(row.top_model || row.model_name || '').trim();
    const upstream = String(row.top_upstream_model || '').trim();
    const tips = [];
    if (model) tips.push(`主要请求模型: ${model}（${row.top_model_calls || 0} 次）`);
    if (upstream) tips.push(`上游物理模型: ${upstream}（${row.top_upstream_calls || 0} 次）`);
    if (!model && !upstream) return '-';
    const title = _cmEscape(tips.join('\n'));
    if (model && upstream && model !== upstream) {
        return `<span title="${title}">${_cmEscape(model)} → <span class="cm-upstream-model">${_cmEscape(upstream)}</span></span>`;
    }
    return `<span title="${title}">${_cmEscape(upstream || model)}</span>`;
}

// 把「密钥 × 账号」扁平行折叠成「密钥 → 账号」两级结构，父级指标由子行求和/加权得到
function _cmKeyGroups(rows) {
    const groups = new Map();
    for (const row of rows || []) {
        const key = String(row.group_key ?? '');
        let group = groups.get(key);
        if (!group) {
            group = {
                key, name: row.api_key_name || '', accounts: [], total: 0, successCount: 0, failedCount: 0,
                tps: 0, gatewayWeighted: 0, inputTokens: 0, outputTokens: 0,
                cacheTokens: 0, thoughtTokens: 0, totalTokens: 0, totalCost: 0,
                currency: row.currency || 'CNY', lastCalledAt: 0,
                lastSuccess: null, lastStatusCode: null,
                taskType: row.task_type, channel: row.channel,
            };
            groups.set(key, group);
        }
        if (!group.name && row.api_key_name) group.name = row.api_key_name;
        const total = Number(row.total || 0);
        group.accounts.push(row);
        group.total += total;
        group.successCount += Number(row.success_count || 0);
        group.failedCount += Number(row.failed_count || 0);
        group.tps += Number(row.tps || 0);
        group.gatewayWeighted += Number(row.avg_gateway_seconds || 0) * total;
        group.inputTokens += Number(row.input_tokens || 0);
        group.outputTokens += Number(row.output_tokens || 0);
        group.cacheTokens += Number(row.cache_tokens || 0);
        group.thoughtTokens += Number(row.thought_tokens || 0);
        group.totalTokens += Number(row.total_tokens || 0);
        group.totalCost += Number(row.total_cost || 0);
        const calledAt = Number(row.last_called_at || 0);
        if (calledAt >= group.lastCalledAt) {
            group.lastCalledAt = calledAt;
            group.lastSuccess = row.last_success;
            group.lastStatusCode = row.last_status_code;
        }
    }
    const list = [...groups.values()];
    for (const group of list) {
        group.leader = group.accounts[0] || {};
        group.taskType = group.leader.task_type || group.taskType;
        group.channel = group.leader.channel || group.channel;
        group.avgGateway = group.total ? group.gatewayWeighted / group.total : 0;
        group.successRate = group.total
            ? Math.round(1000 * group.successCount / group.total) / 10
            : null;
    }
    list.sort((a, b) => b.total - a.total);
    return list;
}

function _cmGroupBar(summary) {
    return `<div class="cm-group-bar">
        <span class="cm-group-summary">${summary}</span>
        <span class="cm-group-actions">
            <button type="button" class="cm-group-btn" onclick="setCallMonitorExpandAll(true)">展开全部</button>
            <button type="button" class="cm-group-btn" onclick="setCallMonitorExpandAll(false)">收起全部</button>
        </span>
    </div>`;
}

function _cmRenderKeyGroups(groups) {
    const rowsHtml = [];
    for (const group of groups) {
        const expanded = callMonitorState.expandedKeys.has(group.key);
        const accountCount = group.accounts.length;
        const tokensTip = `输入 ${_cmFormatTokens(group.inputTokens)} / 输出 ${_cmFormatTokens(group.outputTokens)} / 缓存 ${_cmFormatTokens(group.cacheTokens)} / 思考 ${_cmFormatTokens(group.thoughtTokens)}`;
        rowsHtml.push(`<tr class="cm-group-row">
            <td class="cm-key-cell">
                <button type="button" class="cm-group-toggle" aria-expanded="${expanded}"
                    title="${expanded ? '收起账号明细' : '展开账号明细'}"
                    onclick="toggleCallMonitorKey('${_cmEscape(group.key)}')">
                    <span class="cm-caret${expanded ? ' expanded' : ''}">▸</span>
                    <span class="cm-key-text" title="API Key ID: ${_cmMask(group.key)}">${group.name ? _cmEscape(group.name) : _cmMask(group.key)}</span>
                    <span class="cm-group-accounts">${accountCount} 个账号</span>
                </button>
            </td>
            ${_cmAccountTierCell()}
            ${_cmModelServiceCell(group.leader, _cmKeyModelHtml(group.leader), group.leader.top_model || group.leader.model_name || '')}
            ${_cmResultCell({ status_code: group.lastStatusCode, success: group.lastSuccess })}
            ${_cmRateCell(group.successRate)}
            <td title="成功 ${group.successCount} / 失败 ${group.failedCount}">${group.total}</td>
            <td>${Math.round(group.tps * 1000) / 1000}</td>
            <td>${_cmFormatLatency(group.avgGateway)}</td>
            <td>${_cmFormatTime(group.lastCalledAt)}</td>
            <td title="${tokensTip}">${_cmFormatTokens(group.totalTokens)}</td>
            <td>${_cmFormatCost(group.totalCost, group.currency)}</td>
        </tr>`);

        if (!expanded) continue;
        const visible = group.accounts.slice(0, CM_KEY_ACCOUNT_LIMIT);
        for (const account of visible) {
            const accountTokensTip = `输入 ${_cmFormatTokens(account.input_tokens)} / 输出 ${_cmFormatTokens(account.output_tokens)} / 缓存 ${_cmFormatTokens(account.cache_tokens)} / 思考 ${_cmFormatTokens(account.thought_tokens)}`;
            rowsHtml.push(`<tr class="cm-child-row">
                <td class="cm-key-cell cm-child-cell" title="账号: ${_cmMask(account.user_email || account.credential_name || '-')}（调用 ${account.total} 次）">${_cmMask(account.user_email || account.credential_name || '-')}${_cmWarmupBadge(account)}</td>
                ${_cmAccountTierCell(account)}
                ${_cmModelServiceCell(account, _cmKeyModelHtml(account), account.top_model || account.model_name || '')}
                ${_cmResultCell(account)}
                ${_cmRateCell(account.success_rate)}
                <td title="成功 ${account.success_count} / 失败 ${account.failed_count}">${account.total}</td>
                <td>${account.tps ?? 0}</td>
                <td>${_cmFormatLatency(account.avg_gateway_seconds)}</td>
                <td>${_cmFormatTime(account.last_called_at)}</td>
                <td title="${accountTokensTip}">${_cmFormatTokens(account.total_tokens)}</td>
                <td>${_cmFormatCost(account.total_cost, account.currency)}</td>
            </tr>`);
        }
        if (accountCount > visible.length) {
            rowsHtml.push(`<tr class="cm-group-more"><td colspan="13">还有 ${accountCount - visible.length} 个账号未显示（按调用量降序，仅展示前 ${CM_KEY_ACCOUNT_LIMIT} 个）</td></tr>`);
        }
    }
    return `<div class="cm-table-wrap"><table class="cm-table cm-table-key">
        <thead><tr>
            <th>密钥 / 账号</th>${CM_ACCOUNT_TIER_HEADER}${CM_MODEL_SERVICE_HEADER}<th title="最终 HTTP 状态码与判定；重试过时显示压缩后的链路，悬停看逐次明细">结果</th>
            <th>成功率</th><th>调用</th><th>TPS</th><th>耗时</th><th>时间</th><th>用量</th><th>花费</th>
        </tr></thead>
        <tbody>${rowsHtml.join('')}</tbody>
    </table></div>`;
}

function _cmWarmupBadge(row) {
    if (!row?.warmup_status) return '';
    return buildAntigravityWarmupBadge({
        status: row.warmup_status,
        level: row.warmup_level,
        success_count: row.warmup_success_count,
        config: { max_level: row.warmup_max_level || 3 },
    });
}

function _cmRenderGrouped(rows, view) {
    const firstHead = view === 'account' ? '账号' : 'API KEY';
    const body = rows.map(row => {
        const name = view === 'account' ? (row.user_email || row.group_key) : row.group_key;
        const title = view === 'account' ? '账号' : 'API Key ID';
        const tokensTip = `输入 ${_cmFormatTokens(row.input_tokens)} / 输出 ${_cmFormatTokens(row.output_tokens)} / 缓存 ${_cmFormatTokens(row.cache_tokens)} / 思考 ${_cmFormatTokens(row.thought_tokens)}`;
        return `<tr>
            <td class="cm-key-cell" title="${title}: ${_cmMask(name)}">${_cmMask(name)}${_cmWarmupBadge(row)}</td>
            ${_cmAccountTierCell(row)}
            ${_cmModelServiceCell(row, _cmEscape(row.model_name) || '-', row.model_name || '')}
            ${_cmResultCell(row)}
            ${_cmRateCell(row.success_rate)}
            <td title="成功 ${row.success_count} / 失败 ${row.failed_count}">${row.total}</td>
            <td>${row.tps ?? 0}</td>
            <td>${_cmFormatLatency(row.avg_gateway_seconds)}</td>
            <td>${_cmFormatTime(row.last_called_at)}</td>
            <td title="${tokensTip}">${_cmFormatTokens(row.total_tokens)}</td>
            <td>${_cmFormatCost(row.total_cost, row.currency)}</td>
        </tr>`;
    }).join('');
    return `<div class="cm-table-wrap"><table class="cm-table">
        <thead><tr>
            <th>${firstHead}</th>${CM_ACCOUNT_TIER_HEADER}${CM_MODEL_SERVICE_HEADER}<th title="最终 HTTP 状态码与判定；重试过时显示压缩后的链路，悬停看逐次明细">结果</th>
            <th>成功率</th><th>调用</th><th>TPS</th><th>耗时</th><th>时间</th><th>用量</th><th>花费</th>
        </tr></thead>
        <tbody>${body}</tbody>
    </table></div>`;
}

// 同一状态连续出现时压成 503×3；逐条明细仍在悬停里，不丢信息。
function _cmCompactTexts(texts) {
    const merged = [];
    for (const text of texts) {
        const last = merged[merged.length - 1];
        if (last && last.text === text) last.count += 1;
        else merged.push({ text, count: 1 });
    }
    return merged.map(item => item.count > 1 ? `${item.text}×${item.count}` : item.text).join(' → ');
}

// 「最近状态」和「状态」合成一列：一次请求的最终结果只写一遍（码 + 判定）。
// 结果列：状态码胶囊本身就是判定（绿=成功、红=失败），成功不再写「成功」二字；
// 重试过的请求把尝试次数做成状态码右上角的 ×N，不再占耗时列。
function _cmResultCell(row) {
    const retry = _cmTextRetryCells(row);
    const code = row.status_code ?? row.last_status_code;
    const chip = retry?.status ?? _cmStatusCodeChip(code, row.request_features?.rate_limit ?? null);
    const attempts = Number(row?.timing_details?.attempts);
    // 同状态连击时换号链路已压成「503×2」，不要再叠一个 ×2 上标；只有链路本身
    // 说不出次数（如 503 → 200）才补右上角。
    const chainAlreadyCounts = !!retry && /×\d+/.test(retry.status);
    const attemptsSup = Number.isFinite(attempts) && attempts >= 2 && !chainAlreadyCounts
        ? `<sup class="cm-attempts-sup" title="上游尝试 ${attempts} 次（同一请求内重试/换号，仅保留最终结果）">×${attempts}</sup>`
        : '';
    const success = row.success ?? row.last_success;
    const verdict = success === false
        ? '<span class="cm-verdict is-fail">失败</span>'
        : '';
    return `<td class="cm-result-cell">${chip}${attemptsSup}${verdict}</td>`;
}

function _cmRetryReasonText(reason) {
    // 映射内联在函数里：前端测试按函数名切片加载，模块级常量不在加载范围内。
    if (!reason) return '';
    const labels = {
        hourly_cap: '养号小时预算已满',
        not_selectable: '养号未就绪',
        warmup_unavailable: '养号不可用',
        no_project: '缺少 project_id',
        no_token: '缺少 access_token',
        rate_limited: '本次请求内已限流',
        not_sendable: '本地准入被拒',
    };
    return labels[reason] || String(reason);
}

function _cmTextRetryCells(row) {
    const retry = row.request_features?.text_account_retry;
    if (!retry?.attempts?.length) return null;
    const labels = {sent: '换号 1 次', no_candidate: '无备选账号', not_sent: '未发送', selection_failed: '选取账号失败'};
    const label = labels[retry.state] || '未记录';
    const first = retry.attempts[0];
    const outcome = (attempt, index) => {
        const reason = _cmRetryReasonText(attempt.reason);
        if (index === 1 && retry.state === 'not_sent' && attempt.kind !== 'same_account') {
            return reason ? `未发送（${reason}）` : '未发送';
        }
        if (attempt.status_code == null) return reason ? `未收到响应（${reason}）` : '未收到响应';
        return `HTTP ${attempt.status_code}`;
    };
    const lines = retry.attempts.map((attempt, index) => {
        const stage = attempt.kind === 'same_account' ? '原号重试' : index ? '备选账号' : '原账号';
        const fields = [stage, _cmMask(attempt.user_email || attempt.credential_name, String)];
        const tier = CM_ACCOUNT_TIER_LABELS.get(attempt.account_tier);
        if (tier) fields.push(tier);
        fields.push(outcome(attempt, index));
        if (attempt.model) fields.push(`请求模型 ${attempt.model}`);
        if (index === retry.attempts.length - 1 && row.upstream_model) fields.push(`响应模型 ${row.upstream_model}`);
        if (attempt.elapsed_ms != null) fields.push(`${attempt.elapsed_ms} ms`);
        if (attempt.rate_limit) fields.push(_cmRateLimitText(attempt.rate_limit).detail);
        if (attempt.retry_after) fields.push(`Retry-After: ${attempt.retry_after}`);
        return fields.join(' · ');
    });
    const statusTexts = retry.attempts.map((attempt, index) =>
        attempt.status_code == null
            ? (index === 1 && retry.state === 'not_sent' ? '未发送' : '无响应')
            : String(attempt.status_code));
    const codes = _cmCompactTexts(statusTexts);
    const lastCode = [...retry.attempts].reverse().find(attempt => attempt.status_code != null)?.status_code;
    const tone = lastCode == null ? 'muted' : lastCode < 300 ? 'ok' : lastCode < 500 ? 'warn' : 'fail';
    const chain = `<span class="cm-code cm-code-${tone}">${_cmEscape(codes)}</span>`;
    const outcomes = retry.attempts.map(outcome).join(' → ');
    const stateReason = _cmRetryReasonText(retry.reason);
    const tooltipLines = ['no_candidate', 'selection_failed'].includes(retry.state)
        ? [stateReason ? `${label}（${stateReason}）` : label, ...lines] : lines;
    return {
        status: _cmTooltipTrigger(chain, tooltipLines, `${outcomes}，${label}，查看重试详情`, true),
        account: _cmMask(first.user_email || first.credential_name),
        accountTier: first.account_tier,
        details: `<h4>文本换号 · ${label}</h4><ol>${lines.map(line => `<li>${_cmEscape(line)}</li>`).join('')}</ol>`,
    };
}

function _cmRequestFeatureCell(row, index) {
    const features = row.request_features || {};
    const available = features.capture_id || features.client || features.upstream || features.rate_limit || features.text_account_retry;
    if (!available) return '<span class="cm-muted" title="该请求没有保存正文">未采集</span>';
    return `<button type="button" class="cm-telemetry-link telemetry-active" onclick="showCallMonitorContent(${index})" aria-label="查看请求详情">正文</button>`;
}

async function showCallMonitorContent(index) {
    const previous = document.getElementById('cmRequestContentDialog');
    previous?.close();
    previous?.remove();
    const record = callMonitorState.lastData?.records?.[index];
    const dialog = document.createElement('dialog');
    dialog.id = 'cmRequestContentDialog';
    dialog.className = 'proxy-policy-dialog cm-telemetry-dialog';
    dialog.style.width = 'min(1000px, 92vw)';
    dialog.setAttribute('aria-labelledby', 'cmRequestContentTitle');
    dialog.innerHTML = `<div class="proxy-dialog-head"><h3 id="cmRequestContentTitle">请求详情</h3><button type="button" data-close class="proxy-dialog-close" aria-label="关闭">×</button></div>
        <p data-request class="telemetry-account"></p>
        <p data-rate-limit class="telemetry-account" hidden></p>
        <section data-text-retry hidden></section>
        <div data-content aria-live="polite"><p>正在加载请求详情…</p></div>
        <div class="proxy-dialog-actions"><button type="button" data-close class="secondary">关闭</button></div>`;
    const content = dialog.querySelector('[data-content]');
    const controller = new AbortController();
    dialog.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => dialog.close()));
    dialog.addEventListener('close', () => { controller.abort(); dialog.remove(); }, { once: true });
    document.body.append(dialog);
    dialog.showModal();
    const retry = record && _cmTextRetryCells(record);
    if (retry) {
        const section = dialog.querySelector('[data-text-retry]');
        section.innerHTML = retry.details;
        section.hidden = false;
    }
    if (Number(record?.status_code) === 429) {
        const note = dialog.querySelector('[data-rate-limit]');
        note.textContent = `HTTP 429 · ${_cmRateLimitText(record.request_features?.rate_limit).detail}`;
        note.hidden = false;
    }
    if (callMonitorState.mask) {
        content.textContent = '当前已开启脱敏。请先关闭列表上方的“脱敏”，再查看请求原文。';
        return;
    }
    if (!record?.request_id && record?.id == null) {
        content.textContent = '这条记录没有可用的请求标识，请刷新列表后重试。';
        return;
    }
    dialog.querySelector('[data-request]').textContent = record.request_id || `#${record.id}`;
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
        // 优先用主键 id：面板列表的每行都带 id，走主键查询不必维护 request_id 索引。
        const contentQuery = record?.id != null
            ? `record_id=${encodeURIComponent(record.id)}`
            : `request_id=${encodeURIComponent(record.request_id)}`;
        const response = await fetch(`./call-monitor/content?${contentQuery}`, {
            headers: getAuthHeaders(), cache: 'no-store', signal: controller.signal
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);
        if (!dialog.isConnected) return;
        if (callMonitorState.mask) {
            dialog.close();
            return;
        }
        content.replaceChildren();
        if (data.capture_id) {
            const notice = document.createElement('p');
            notice.textContent = `采集 ID：${data.capture_id}。${data.capture_state === 'available' ? '正文可能包含截断或省略标记。' : '正文未保存、已过期或因容量上限被淘汰，可导出剩余特征和尝试记录。'}`;
            content.append(notice);
            const download = document.createElement('button');
            download.type = 'button';
            download.textContent = '导出全部尝试与异常证据';
            download.onclick = () => downloadCaptureEvidence({ request_id: data.capture_id }, download);
            content.append(download);
        }
        const stages = data.request_details || {};
        for (const [stage, label] of [['client', '客户端原始请求'], ['upstream', '实际发送至上游']]) {
            const title = document.createElement('h4');
            title.textContent = label;
            content.append(title);
            const snapshot = stages[stage];
            if (!snapshot) {
                const empty = document.createElement('p');
                empty.textContent = '未采集该阶段内容';
                content.append(empty);
                continue;
            }
            for (const part of ['system', 'messages', 'tools', 'parameters']) {
                const section = document.createElement('details');
                section.open = part === 'system';
                const summary = document.createElement('summary');
                const feature = data.request_features?.[stage]?.parts?.[part];
                summary.textContent = `${part}${feature ? ` · ${feature.bytes} bytes · SHA-256 ${feature.sha256}` : ''}`;
                const pre = document.createElement('pre');
                pre.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;background:#f8fafc;padding:12px;max-height:45vh;overflow:auto;';
                pre.textContent = JSON.stringify(snapshot[part], null, 2);
                section.append(summary, pre);
                content.append(section);
            }
        }
    } catch (error) {
        if (!dialog.isConnected) return;
        content.textContent = error.name === 'AbortError'
            ? '请求详情加载超时，请关闭窗口后重试。'
            : `请求详情加载失败：${error.message}`;
    } finally {
        clearTimeout(timeout);
    }
}

function _telemetryFacts(entries) {
    return `<dl class="telemetry-facts">${entries.map(([label, value, wide]) =>
        `<div${wide ? ' class="telemetry-fact-wide"' : ''}><dt>${_cmEscape(label)}</dt><dd>${_cmEscape(value)}</dd></div>`
    ).join('')}</dl>`;
}

const CM_TELEMETRY_LABELS = {
    queued: '排队中', sending: '发送中', preview: '本地预览', sent: 'HTTP 成功',
    send_failed: '发送失败', discarded_binding_changed: '旧版记录：校验未通过',
    retrying: '等待重试', rate_limited: '上游限流，重试未成功', server_failed: '上游异常，重试未成功',
    send_timeout: '发送超时', transport_failed: '连接失败', http_rejected: '上游拒绝',
    authentication_failed: '认证失败', authentication_expired: '令牌过期，刷新未成功', authentication_unavailable: '缺少令牌',
    discarded_expired: '排队超过 5 分钟', discarded_account_deleted: '账号已删除',
    discarded_account_disabled: '账号已停用', discarded_identity_changed: '账号身份已变化',
    discarded_policy_changed: '遥测设置已更新', discarded_environment_changed: '旧环境事件，已丢弃',
    discarded_route_unavailable: '账号出口不可用', discarded_queue_full: '账号队列已满',
    discarded_worker_limit: '发送账号数达到上限', discarded_shutdown: '服务关闭，未发送',
    preview_write_failed: '预览写入失败', processing_failed: '处理失败',
    send_retired: '发送已下线（仅保留本地预览）'
};

// 遥测与请求详情合并成一列：同一个请求的两个入口，语义接近，不再各占一列。
function _cmDetailCell(row, index) {
    const parts = [];
    if (!row.channel || row.channel === 'antigravity') parts.push(_cmTelemetryCell(row, index));
    parts.push(_cmRequestFeatureCell(row, index));
    return `<td class="cm-detail-cell">${parts.join('<span class="cm-detail-sep" aria-hidden="true"></span>')}</td>`;
}

function _cmTelemetryCell(row, index) {
    if (row.channel && row.channel !== 'antigravity') return '<span class="cm-muted">不适用</span>';
    const info = row.telemetry || {};
    const labels = (info.outcomes || []).map(value => CM_TELEMETRY_LABELS[value] || '未知状态');
    const label = info.count ? labels.join(' / ') : '未记录';
    const tone = (info.outcomes || []).some(value => ['send_failed', 'preview_write_failed', 'processing_failed', 'rate_limited', 'server_failed', 'send_timeout', 'transport_failed', 'http_rejected', 'authentication_failed', 'authentication_expired', 'authentication_unavailable', 'discarded_queue_full'].includes(value)) ? 'error' : info.count ? 'active' : 'muted';
    return `<button type="button" class="cm-telemetry-link telemetry-${tone}" onclick="showCallMonitorTelemetry(${index})" aria-label="查看遥测：${_cmEscape(label)}">${_cmEscape(label)}${info.count > 1 ? ` · ${info.count} 条` : ''}</button>`;
}

async function showCallMonitorTelemetry(index) {
    if (callMonitorState.mask) {
        showStatus('请先关闭脱敏，再查看账号遥测详情', 'info');
        return;
    }
    const row = callMonitorState.lastData?.records?.[index];
    if (!row) return;
    document.getElementById('cmTelemetryDialog')?.close();
    const dialog = document.createElement('dialog');
    dialog.id = 'cmTelemetryDialog';
    dialog.className = 'proxy-policy-dialog cm-telemetry-dialog';
    dialog.setAttribute('aria-labelledby', 'cmTelemetryTitle');
    dialog.innerHTML = `<div class="proxy-dialog-head"><h3 id="cmTelemetryTitle">本次请求遥测</h3><button type="button" data-close class="proxy-dialog-close" aria-label="关闭">×</button></div>
        <p data-account class="telemetry-account"></p>
        <p class="telemetry-help">本次请求的实际事件与发送结果。HTTP 成功不代表 Google 已采用事件。</p>
        <div data-events aria-live="polite"></div>
        <div class="proxy-dialog-actions"><button type="button" data-refresh>刷新状态</button><button type="button" data-close>关闭</button></div>`;
    dialog.querySelector('[data-account]').textContent = row.user_email || row.credential_name || '未知账号';
    const content = dialog.querySelector('[data-events]');
    const refresh = dialog.querySelector('[data-refresh]');
    const load = async () => {
        refresh.disabled = true;
        content.textContent = '正在加载遥测信息…';
        try {
            if (!row.timing_id) {
                content.textContent = '该历史请求没有关联标识，无法追溯遥测信息。';
                return;
            }
            const params = new URLSearchParams({ timing_id: row.timing_id, credential_name: row.credential_name || '' });
            const response = await fetch(`./call-monitor/telemetry?${params}`, { headers: getAuthHeaders(), cache: 'no-store' });
            const data = await response.json();
            if (!response.ok) throw new Error(data.detail || '加载失败');
            if (!dialog.isConnected) return;
            content.replaceChildren();
            if (!data.events?.length) {
                content.textContent = '本次请求暂无遥测记录。可能未启用、未满足账号与环境校验、仍在处理，或记录已到期清理；不会用当前账号设置推断历史状态。';
                return;
            }
            for (const item of data.events) {
                const section = document.createElement('section');
                section.className = 'cm-telemetry-event';
                const heading = document.createElement('h4');
                heading.textContent = CM_TELEMETRY_LABELS[item.outcome] || '未知状态';
                const summary = document.createElement('p');
                const mode = item.mode === 'preview' ? '仅本地预览' : '发送至 Google';
                summary.textContent = `${mode} · ${item.attempts} 次发送尝试${item.http_status ? ` · HTTP ${item.http_status}` : ''} · ${new Date(item.updated_at * 1000).toLocaleString()}`;
                const facts = document.createElement('div');
                facts.innerHTML = _telemetryFacts([
                    ['模型', item.event.model_id || '—'],
                    ['模型请求耗时', `${item.event.duration_ms ?? '—'} ms`],
                    ['排队耗时', `${item.event._delivery?.queue_ms ?? '—'} ms`],
                    ['发送累计耗时', `${item.event._delivery?.send_ms ?? '—'} ms`],
                    ['遥测总耗时', `${item.event._delivery?.total_ms ?? '—'} ms`],
                    ['本批事件数', item.event._delivery?.batch_size ?? '—'],
                    ['输入 / 输出用量', `${item.event.promptTokenCount ?? '—'} / ${item.event.candidatesTokenCount ?? '—'}`],
                    ['请求结果', ({ completed: '已完成', incomplete: '未完成', cancelled: '已取消', network_error: '网络错误', http_error: '请求失败' })[item.event.outcome] || '未知']
                ]);
                const binding = document.createElement('details');
                const bindingTitle = document.createElement('summary');
                bindingTitle.textContent = '账号与环境绑定';
                const bindingContent = document.createElement('div');
                bindingContent.innerHTML = _telemetryFacts([
                    ['账号', item.filename], ['传输', item.binding.native_transport ? '原生传输' : 'HTTP 客户端'],
                    ['安装标识', item.binding.installation_id, true],
                    ['环境摘要', item.binding.environment_ref, true],
                    ['出口摘要', item.binding.route_ref || '未记录', true],
                    ['UA', item.binding.user_agent, true], ['事件 ID', item.event_id, true]
                ]);
                binding.append(bindingTitle, bindingContent);
                const details = document.createElement('details');
                const title = document.createElement('summary');
                title.textContent = item.event._wire ? '查看发送字段 · Hub 协议' : '查看历史事件字段';
                const fields = document.createElement('pre');
                fields.className = 'cm-telemetry-json';
                fields.textContent = JSON.stringify(item.event._wire || item.event, null, 2);
                details.append(title, fields);
                const diagnostics = document.createElement('details');
                const diagnosticsTitle = document.createElement('summary');
                diagnosticsTitle.textContent = '本地诊断 · 不发送';
                const diagnosticsFields = document.createElement('pre');
                diagnosticsFields.className = 'cm-telemetry-json';
                diagnosticsFields.textContent = JSON.stringify({ event_id: item.event_id,
                    http_status: item.event.http_status, outcome: item.event.outcome,
                    duration_ms: item.event.duration_ms, delivery: item.event._delivery }, null, 2);
                diagnostics.append(diagnosticsTitle, diagnosticsFields);
                section.append(heading, summary, facts, binding, details);
                if (item.event._wire) section.append(diagnostics);
                content.append(section);
            }
            const retention = document.createElement('p');
            retention.className = 'proxy-dialog-copy';
            retention.textContent = `遥测历史最多保留 ${data.retention_days} 天、${data.max_events.toLocaleString()} 条，删除账号时一并清理。`;
            content.append(retention);
        } catch (error) {
            content.textContent = `遥测信息加载失败：${error.message}。请点击刷新重试。`;
        } finally { refresh.disabled = false; }
    };
    dialog.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => dialog.close()));
    refresh.addEventListener('click', load);
    dialog.addEventListener('close', () => dialog.remove(), { once: true });
    document.body.append(dialog);
    dialog.showModal();
    await load();
}

function _cmRenderRealtime(records) {
    const body = records.map((row, index) => {
        const retry = _cmTextRetryCells(row);
        const account = retry?.account ?? _cmMask(row.user_email || row.credential_name);
        const tier = retry ? retry.accountTier : row.account_tier;
        const tokensTip = `输入 ${_cmFormatTokens(row.input_tokens)} / 输出 ${_cmFormatTokens(row.output_tokens)} / 缓存 ${_cmFormatTokens(row.cache_tokens)} / 思考 ${_cmFormatTokens(row.thought_tokens)}`;
        return `<tr>
            <td class="cm-key-cell" title="API Key ID: ${_cmEscape(row.api_key_id)}">${_cmEscape(row.api_key_name || '未命名密钥')}</td>
            ${_cmModelCell(row)}
            ${_cmResultCell(row)}
            <td>${_cmLatencyCell(row)}</td>
            <td>${_cmFormatTime(row.created_at)}</td>
            <td title="${tokensTip}">${_cmFormatTokens(row.total_tokens)}</td>
            <td>${_cmFormatCost(row.total_cost, row.currency)}</td>
            <td class="cm-key-cell cm-realtime-account" title="账号: ${account}">
                <span class="cm-account-label">${account}${_cmAccountTierBadge(tier)}${retry ? '' : _cmWarmupBadge(row)}</span>
            </td>
            ${_cmDetailCell(row, index)}
        </tr>`;
    }).join('');
    return `<div class="cm-table-wrap"><table class="cm-table">
        <thead><tr>
            <th>密钥名称</th>${CM_MODEL_HEADER}<th title="最终 HTTP 状态码与判定；重试过时显示压缩后的链路，悬停看逐次明细">结果</th>
            <th>总耗时</th><th>时间</th><th>用量</th><th>花费</th><th class="cm-realtime-account">账号</th><th>详情</th>
        </tr></thead>
        <tbody>${body}</tbody>
    </table></div>`;
}

// 分页条：上一页/页码窗口/下一页 + 每页条数（20/50/100）
function _cmPaginationBar(total, totalPages, infoText) {
    if (!total || totalPages <= 1) return '';
    const page = Math.min(callMonitorState.page, totalPages);
    const btn = (p, label, disabled, active = false) =>
        `<button type="button" class="cm-page-btn${active ? ' active' : ''}"${disabled ? ' disabled' : ''} onclick="setCallMonitorPage(${p})">${label}</button>`;

    const wanted = new Set([1, totalPages]);
    for (let p = page - 2; p <= page + 2; p++) {
        if (p >= 1 && p <= totalPages) wanted.add(p);
    }
    const pages = [...wanted].sort((a, b) => a - b);
    let nums = '';
    let prev = 0;
    for (const p of pages) {
        if (p - prev > 1) nums += '<span class="cm-page-ellipsis">…</span>';
        nums += btn(p, String(p), false, p === page);
        prev = p;
    }

    return `<div class="cm-pagination">
        <span class="cm-page-info">${infoText || `共 ${total} 条 · 第 ${page} / ${totalPages} 页`}</span>
        <div class="cm-page-controls">
            ${btn(page - 1, '‹ 上一页', page <= 1)}
            ${nums}
            ${btn(page + 1, '下一页 ›', page >= totalPages)}
        </div>
        <select class="cm-select" onchange="onCallMonitorPageSizeChange(this)" aria-label="每页条数">
            ${[20, 50, 100].map(n => `<option value="${n}"${n === callMonitorState.pageSize ? ' selected' : ''}>${n} 条/页</option>`).join('')}
        </select>
    </div>`;
}

function renderCallMonitor() {
    closeCallMonitorLatency();
    const content = document.getElementById('callMonitorContent');
    const data = callMonitorState.lastData;
    if (!content || !data) return;
    const counters = data.counters || {};
    _cmUpdateChrome(counters);

    let note = '';
    if (data.degraded) {
        note = '<div class="status info" style="margin-bottom:10px;">当前存储后端不支持持久化调用记录，仅展示内存中的最近数据。</div>';
    }
    if (callMonitorState.view === 'realtime') {
        const records = data.records || [];
        const total = data.total ?? records.length;
        const totalPages = Math.max(1, parseInt(data.total_pages, 10) || 1);
        content.innerHTML = note
            + (records.length ? _cmRenderRealtime(records) : _cmEmptyState())
            + _cmPaginationBar(total, totalPages);
    } else if (callMonitorState.view === 'key') {
        // 密钥 → 账号：按密钥分页，展开后显示该密钥在各上游账号上的明细
        const rows = data.rows || [];
        const groups = _cmKeyGroups(rows);
        const totalPages = Math.max(1, Math.ceil(groups.length / callMonitorState.pageSize));
        const page = Math.min(callMonitorState.page, totalPages);
        const start = (page - 1) * callMonitorState.pageSize;
        const pageGroups = groups.slice(start, start + callMonitorState.pageSize);
        const summary = `共 ${groups.length} 个密钥 · ${rows.length} 条账号记录`;
        content.innerHTML = note
            + (pageGroups.length
                ? _cmGroupBar(summary) + _cmRenderKeyGroups(pageGroups)
                : _cmEmptyState())
            + _cmPaginationBar(
                groups.length,
                totalPages,
                `${summary} · 第 ${page} / ${totalPages} 页`
            );
    } else {
        const rows = data.rows || [];
        const totalPages = Math.max(1, Math.ceil(rows.length / callMonitorState.pageSize));
        const page = Math.min(callMonitorState.page, totalPages);
        const start = (page - 1) * callMonitorState.pageSize;
        const pageRows = rows.slice(start, start + callMonitorState.pageSize);
        content.innerHTML = note
            + (pageRows.length ? _cmRenderGrouped(pageRows, callMonitorState.view) : _cmEmptyState())
            + _cmPaginationBar(rows.length, totalPages);
    }
}

function stopCallMonitorAutoRefresh() {
    closeCallMonitorLatency();
    if (AppState.callMonitorRefreshInterval) {
        clearInterval(AppState.callMonitorRefreshInterval);
        AppState.callMonitorRefreshInterval = null;
    }
}

function startCallMonitorAutoRefresh() {
    stopCallMonitorAutoRefresh();
    AppState.callMonitorRefreshInterval = setInterval(() => {
        const tab = document.getElementById('call-monitorTab');
        if (document.visibilityState !== 'visible' || !tab?.classList.contains('active')) return;
        if (!callMonitorState.historyBuilding && (!callMonitorState.autoRefresh || callMonitorState.range !== 'recent')) return;
        loadCallMonitor({ silent: true });
    }, 10000);
}

// ==================== 调用统计（独立 Tab，凭证 × 模型 成功率） ====================

function _escapeStatsHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
}

function _modelStatsRateCell(rate) {
    if (rate === null || rate === undefined) return '<td>-</td>';
    const color = rate >= 95 ? '#28a745' : rate >= 80 ? '#e6a23c' : '#dc3545';
    return `<td style="color: ${color}; font-weight: bold;">${rate}%</td>`;
}

// 套餐级别徽章
function _statsTierBadge(tier) {
    if (!tier) return '';
    const t = String(tier).toLowerCase();
    return ` <span class="tier-badge tier-${_escapeStatsHtml(t)}">${_escapeStatsHtml(t.toUpperCase())}</span>`;
}

// 账号显示名：优先邮箱 + 套餐徽章，缺失时回退文件名
function _statsAccountLabel(row) {
    const email = row.user_email;
    const filename = row.credential_name || '';
    const badge = _statsTierBadge(row.tier);
    if (email) {
        return `<div>${_escapeStatsHtml(email)}${badge}</div>` +
            `<div class="model-stats-sub">${_escapeStatsHtml(filename)}</div>`;
    }
    return `<div>${_escapeStatsHtml(filename)}${badge}</div>`;
}

// 成功(绿)/失败(红) 堆叠条形图单元格
function _statsBarCell(success, failed) {
    const total = success + failed;
    if (!total) return '<td class="stats-bar-cell">-</td>';
    const okPct = Math.round(1000 * success / total) / 10;
    return `<td class="stats-bar-cell">` +
        `<div class="stats-bar" title="成功 ${success} / 失败 ${failed}">` +
        `<span class="ok" style="width:${okPct}%"></span>` +
        `<span class="fail" style="width:${100 - okPct}%"></span>` +
        `</div></td>`;
}

// 平均耗时（秒）：total/count，无样本显示 -
function _statsAvgSeconds(total, count) {
    if (!count) return '-';
    return (total / count).toFixed(2) + 's';
}

// 计数 + 成功率 + 平均耗时 + 分布图的一组单元格
function _statsCountCells(row) {
    return `<td>${row.total}</td><td>${row.success_count}</td><td>${row.failed_count}</td>` +
        _modelStatsRateCell(row.success_rate) +
        `<td>${_statsAvgSeconds(row.upstream_total_seconds, row.upstream_timed_count)}</td>` +
        `<td>${_statsAvgSeconds(row.gateway_total_seconds, row.gateway_timed_count)}</td>` +
        _statsBarCell(row.success_count, row.failed_count);
}

function _renderStatsTable(title, headers, bodyRows, colspan) {
    return `<h4 class="model-stats-title">${title}</h4>
        <table class="model-stats-table">
            <thead><tr>${headers}</tr></thead>
            <tbody>${bodyRows || `<tr><td colspan="${colspan}" style="text-align:center;">暂无统计数据</td></tr>`}</tbody>
        </table>`;
}

// 本地聚合：按 keyFn 分组累加，附带邮箱/套餐（取第一个非空值）
function _aggregateStatsRows(rows, keyFn, initFn) {
    const grouped = new Map();
    rows.forEach(row => {
        const key = keyFn(row);
        let entry = grouped.get(key);
        if (!entry) {
            entry = {
                ...initFn(row),
                success_count: 0, failed_count: 0, user_email: null, tier: null,
                upstream_total_seconds: 0, upstream_timed_count: 0,
                gateway_total_seconds: 0, gateway_timed_count: 0,
            };
            grouped.set(key, entry);
        }
        entry.success_count += row.success_count;
        entry.failed_count += row.failed_count;
        entry.upstream_total_seconds += row.upstream_total_seconds || 0;
        entry.upstream_timed_count += row.upstream_timed_count || 0;
        entry.gateway_total_seconds += row.gateway_total_seconds || 0;
        entry.gateway_timed_count += row.gateway_timed_count || 0;
        if (!entry.user_email && row.user_email) entry.user_email = row.user_email;
        if (!entry.tier && row.tier) entry.tier = row.tier;
    });
    const result = [...grouped.values()].map(entry => {
        const total = entry.success_count + entry.failed_count;
        return {
            ...entry,
            total,
            success_rate: total ? Math.round(1000 * entry.success_count / total) / 10 : null,
        };
    });
    result.sort((a, b) => b.total - a.total);
    return result;
}

// 只统计 Antigravity 模式
const statsTabState = {
    mode: 'antigravity', date: null, credential: '', model: '', tier: '', rawStats: [],
    autoRefresh: true, detailsOpen: false, lastUpdated: null
};

function onStatsTabDateChange(input) {
    statsTabState.date = input.value || '';
    loadModelStatsTab();
}

function resetStatsTabDate() {
    statsTabState.date = '';
    loadModelStatsTab();
}

// 账号/模型/套餐筛选：仅本地重算，不重新请求
function onStatsFilterChange() {
    statsTabState.credential = document.getElementById('statsFilterCredential').value || '';
    statsTabState.model = document.getElementById('statsFilterModel').value || '';
    statsTabState.tier = document.getElementById('statsFilterTier').value || '';
    renderStatsView();
}

function _statsOptions(values, current) {
    const list = values.slice();
    // 当前选中值不在选项里（例如换日期后该账号无数据）时保留选项，避免选择被静默丢弃
    if (current && !list.includes(current)) list.unshift(current);
    return list.map(v =>
        `<option value="${_escapeStatsHtml(v)}"${v === current ? ' selected' : ''}>${_escapeStatsHtml(v)}</option>`
    ).join('');
}

// KPI 卡片行：总调用 / 成功率 / 成功 / 失败（统计当前筛选结果）
function _renderStatsKpis(rows) {
    const ok = rows.reduce((s, r) => s + r.success_count, 0);
    const fail = rows.reduce((s, r) => s + r.failed_count, 0);
    const total = ok + fail;
    const rate = total ? Math.round(1000 * ok / total) / 10 : null;
    const rateColor = rate === null ? '#868e96' : rate >= 95 ? '#28a745' : rate >= 80 ? '#e6a23c' : '#dc3545';
    const card = (value, label, color) =>
        `<div class="stats-kpi"><div class="stats-kpi-value"${color ? ` style="color:${color};"` : ''}>${value}</div>` +
        `<div class="stats-kpi-label">${label}</div></div>`;
    return `<div class="model-stats-kpis">` +
        card(total, '总调用') +
        card(rate === null ? '-' : rate + '%', '成功率', rateColor) +
        card(ok, '成功', '#28a745') +
        card(fail, '失败', '#dc3545') +
        `</div>`;
}

// 任务类型环形图（普通请求 vs 生图任务），纯 SVG 无外部依赖
function _renderStatsTaskDonut(byTaskType) {
    const chat = byTaskType.find(r => r.task_type === 'chat');
    const image = byTaskType.find(r => r.task_type === 'image');
    const chatTotal = chat ? chat.total : 0;
    const imageTotal = image ? image.total : 0;
    const total = chatTotal + imageTotal;
    const legendItem = (label, row, count, color) => {
        const pct = total ? Math.round(1000 * count / total) / 10 : 0;
        const rate = row && row.success_rate !== null ? `${row.success_rate}% 成功率` : '无数据';
        return `<div class="stats-donut-legend-item">` +
            `<span class="stats-dot" style="background:${color};"></span>` +
            `<span>${label} <strong>${count}</strong>（${pct}%，${rate}）</span></div>`;
    };
    // r=15.9155 → 周长 100，stroke-dasharray 直接按百分比分段
    const imagePct = total ? Math.round(1000 * imageTotal / total) / 10 : 0;
    const chatPct = total ? Math.round(1000 * chatTotal / total) / 10 : 0;
    const donut = total ? `<svg viewBox="0 0 42 42" class="stats-donut">` +
        `<circle cx="21" cy="21" r="15.9155" fill="none" stroke="#e9ecef" stroke-width="6"></circle>` +
        `<circle cx="21" cy="21" r="15.9155" fill="none" stroke="#6f42c1" stroke-width="6" stroke-dasharray="${imagePct} ${100 - imagePct}" stroke-dashoffset="25"></circle>` +
        `<circle cx="21" cy="21" r="15.9155" fill="none" stroke="#007bff" stroke-width="6" stroke-dasharray="${chatPct} ${100 - chatPct}" stroke-dashoffset="${25 - imagePct}"></circle>` +
        `</svg>` : '<div class="stats-chart-empty">暂无统计数据</div>';
    return `<div class="stats-chart-card"><h4 class="model-stats-title">按任务类型</h4>` +
        `<div class="stats-donut-wrap">${donut}<div class="stats-donut-legend">` +
        legendItem('💬 普通请求', chat, chatTotal, '#007bff') +
        legendItem('🖼️ 生图任务', image, imageTotal, '#6f42c1') +
        `</div></div></div>`;
}

// 通用横向堆叠条形图（成功绿 / 失败红），条长按 total 相对最大值占比
function _renderStatsBarChart(title, rows, labelFn, note) {
    const max = Math.max(0, ...rows.map(r => r.total));
    const body = rows.length && max ? rows.map(row => {
        const widthPct = Math.max(2, Math.round(1000 * row.total / max) / 10);
        const okPct = row.total ? Math.round(1000 * row.success_count / row.total) / 10 : 0;
        const rate = row.success_rate;
        const rateColor = rate === null ? '#868e96' : rate >= 95 ? '#28a745' : rate >= 80 ? '#e6a23c' : '#dc3545';
        const label = labelFn(row);
        return `<div class="stats-bar-row" title="${_escapeStatsHtml(label)}：总 ${row.total}，成功 ${row.success_count}，失败 ${row.failed_count}">` +
            `<div class="stats-bar-label">${_escapeStatsHtml(label)}</div>` +
            `<div class="stats-bar-track"><div class="stats-bar-fill" style="width:${widthPct}%">` +
            `<span class="ok" style="width:${okPct}%"></span><span class="fail" style="width:${100 - okPct}%"></span>` +
            `</div></div>` +
            `<div class="stats-bar-value">${row.total} <span style="color:${rateColor};">${rate === null ? '-' : rate + '%'}</span></div>` +
            `</div>`;
    }).join('') : '<div class="stats-chart-empty">暂无统计数据</div>';
    return `<div class="stats-chart-card"><h4 class="model-stats-title">${title}</h4>${body}` +
        (note ? `<div class="model-stats-note">${note}</div>` : '') + `</div>`;
}

function onStatsDetailsToggle(el) { statsTabState.detailsOpen = el.open; }
function onStatsAutoRefreshToggle(checkbox) { statsTabState.autoRefresh = !!checkbox.checked; }

function renderStatsView() {
    const section = document.getElementById('modelStatsTabContent');
    if (!section) return;

    const { credential, model, tier, rawStats } = statsTabState;
    const safeDate = statsTabState.date;

    const filtered = rawStats.filter(row =>
        (!credential || row.credential_name === credential) &&
        (!model || row.model_name === model) &&
        (!tier || String(row.tier || '').toLowerCase() === tier)
    );

    const byModel = _aggregateStatsRows(filtered, r => r.model_name, r => ({ model_name: r.model_name }));
    const byAccount = _aggregateStatsRows(filtered, r => r.credential_name, r => ({ credential_name: r.credential_name }));
    const detail = _aggregateStatsRows(
        filtered,
        r => `${r.credential_name}\n${r.model_name}`,
        r => ({ credential_name: r.credential_name, model_name: r.model_name })
    );
    // 任务类型：模型名含 image 判为生图任务，其余为普通请求
    const byTaskType = _aggregateStatsRows(
        filtered,
        r => (String(r.model_name || '').toLowerCase().includes('image') ? 'image' : 'chat'),
        r => ({ task_type: String(r.model_name || '').toLowerCase().includes('image') ? 'image' : 'chat' })
    );

    const uniq = arr => [...new Set(arr)].sort();
    const accounts = uniq(rawStats.map(r => r.credential_name).filter(Boolean));
    const models = uniq(rawStats.map(r => r.model_name).filter(Boolean));
    const tiers = uniq(rawStats.map(r => String(r.tier || '').toLowerCase()).filter(Boolean));
    const emailByCred = {};
    rawStats.forEach(r => { if (r.user_email && !emailByCred[r.credential_name]) emailByCred[r.credential_name] = r.user_email; });

    const accountList = accounts.slice();
    if (credential && !accountList.includes(credential)) accountList.unshift(credential);
    const accountOptions = accountList.map(v =>
        `<option value="${_escapeStatsHtml(v)}"${v === credential ? ' selected' : ''}>` +
        `${_escapeStatsHtml(emailByCred[v] || v)}</option>`
    ).join('');

    const header = `<div class="model-stats-filter">
        <label>📅 日期：</label>
        <input type="date" value="${safeDate}"
            onchange="onStatsTabDateChange(this)">
        <button class="btn btn-small" onclick="resetStatsTabDate()"
            ${safeDate ? '' : 'disabled'}>全部</button>
        <label>👤 账号：</label>
        <select id="statsFilterCredential" onchange="onStatsFilterChange()">
            <option value="">全部</option>${accountOptions}
        </select>
        <label>🧠 模型：</label>
        <select id="statsFilterModel" onchange="onStatsFilterChange()">
            <option value="">全部</option>${_statsOptions(models, model)}
        </select>
        <label>🏷️ 套餐：</label>
        <select id="statsFilterTier" onchange="onStatsFilterChange()">
            <option value="">全部</option>${_statsOptions(tiers, tier)}
        </select>
        <span class="model-stats-note" style="margin-top: 0;">
            ${safeDate ? `当前：${safeDate}（北京时间）` : '当前：全量累计'}
        </span>
        <label class="stats-autorefresh-toggle" title="开启后每 10 秒自动拉取一次最新统计">
            <input type="checkbox" ${statsTabState.autoRefresh ? 'checked' : ''}
                onchange="onStatsAutoRefreshToggle(this)"> 自动刷新
        </label>
        ${statsTabState.lastUpdated ? `<span class="model-stats-note" style="margin-top: 0;">更新于 ${statsTabState.lastUpdated}</span>` : ''}
    </div>`;

    const taskTypeRows = byTaskType.map(row =>
        `<tr><td>${row.task_type === 'image' ? '🖼️ 生图任务' : '💬 普通请求'}</td>${_statsCountCells(row)}</tr>`
    ).join('');
    const modelRows = byModel.map(row =>
        `<tr><td>${_escapeStatsHtml(row.model_name)}</td>${_statsCountCells(row)}</tr>`
    ).join('');
    const accountRows = byAccount.map(row =>
        `<tr><td>${_statsAccountLabel(row)}</td>${_statsCountCells(row)}</tr>`
    ).join('');
    const detailRows = detail.map(row =>
        `<tr><td>${_statsAccountLabel(row)}</td><td>${_escapeStatsHtml(row.model_name)}</td>${_statsCountCells(row)}</tr>`
    ).join('');

    const latencyHeaders = '<th>平均上游</th><th>平均网关</th>';
    const accountTop = byAccount.slice(0, 10);
    const chartsHtml =
        _renderStatsKpis(filtered) +
        '<div class="model-stats-charts">' +
        _renderStatsTaskDonut(byTaskType) +
        _renderStatsBarChart('按模型统计', byModel, r => r.model_name) +
        _renderStatsBarChart(
            '按账号调用 Top 10', accountTop,
            r => r.user_email || r.credential_name,
            byAccount.length > accountTop.length ? `其余 ${byAccount.length - accountTop.length} 个账号见下方明细表格` : ''
        ) +
        '</div>';
    const tablesHtml =
        `<details class="model-stats-details"${statsTabState.detailsOpen ? ' open' : ''} ontoggle="onStatsDetailsToggle(this)">` +
        '<summary>📋 明细表格（含平均耗时与分布，点击展开）</summary>' +
        _renderStatsTable('按任务类型统计（时效性）',
            `<th>任务类型</th><th>总调用</th><th>成功</th><th>失败</th><th>成功率</th>${latencyHeaders}<th>分布</th>`,
            taskTypeRows, 8) +
        _renderStatsTable('按模型统计',
            `<th>模型</th><th>总调用</th><th>成功</th><th>失败</th><th>成功率</th>${latencyHeaders}<th>分布</th>`,
            modelRows, 8) +
        _renderStatsTable('按账号统计（邮箱）',
            `<th>账号</th><th>总调用</th><th>成功</th><th>失败</th><th>成功率</th>${latencyHeaders}<th>分布</th>`,
            accountRows, 8) +
        _renderStatsTable('账号 × 模型 明细',
            `<th>账号</th><th>模型</th><th>总调用</th><th>成功</th><th>失败</th><th>成功率</th>${latencyHeaders}<th>分布</th>`,
            detailRows, 9) +
        '</details>';
    section.innerHTML = header + chartsHtml + tablesHtml +
        '<div class="model-stats-note">统计口径：每次上游调用尝试（含重试中的单账号失败），自累计计数启用起。' +
        '平均上游 = 网关向上游发请求到上游给出结果的平均耗时；平均网关 = 请求到达网关到结果确定的平均耗时（流式为收到首 chunk，每请求只记一次）。</div>';
}

async function loadModelStatsTab(options = {}) {
    const section = document.getElementById('modelStatsTabContent');
    if (!section) return;
    // 首次打开默认查询北京时间今天；空字符串仍表示用户主动选择“全部”。
    if (statsTabState.date === null) {
        statsTabState.date = new Date(Date.now() + 8 * 60 * 60 * 1000).toISOString().slice(0, 10);
    }
    // silent：自动刷新触发时不打断当前视图（不显示加载占位、失败保留旧数据）
    const silent = !!options.silent;

    const mode = statsTabState.mode;
    // 只允许合法日期串，防止注入
    const safeDate = /^\d{4}-\d{2}-\d{2}$/.test(statsTabState.date) ? statsTabState.date : '';
    statsTabState.date = safeDate;

    if (!silent) section.innerHTML = '<div class="loading">正在加载统计...</div>';
    try {
        const query = safeDate ? `&date=${safeDate}` : '';
        const response = await fetch(`./creds/model-stats?mode=${mode}${query}`, {
            headers: getAuthHeaders()
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || `HTTP ${response.status}`);

        statsTabState.rawStats = data.stats || [];
        statsTabState.lastUpdated = new Date().toLocaleTimeString('zh-CN', { hour12: false });
        renderStatsView();
    } catch (error) {
        if (silent) return;
        section.innerHTML = `<div class="status error">加载统计失败: ${_escapeStatsHtml(error.message)}</div>`;
    }
}

function stopStatsAutoRefresh() {
    if (AppState.statsRefreshInterval) {
        clearInterval(AppState.statsRefreshInterval);
        AppState.statsRefreshInterval = null;
    }
}

function startStatsAutoRefresh() {
    stopStatsAutoRefresh();
    AppState.statsRefreshInterval = setInterval(() => {
        const statsTab = document.getElementById('model-statsTab');
        if (document.visibilityState !== 'visible' || !statsTab?.classList.contains('active')) return;
        if (!statsTabState.autoRefresh) return;
        loadModelStatsTab({ silent: true });
    }, 10000);
}

function applyAntigravityStatusFilter() { AppState.antigravityCreds.applyStatusFilter(); }
function changeAntigravityPage(direction) { AppState.antigravityCreds.changePage(direction); }
function changeAntigravityPageSize() { AppState.antigravityCreds.changePageSize(); }
function toggleAntigravityFileSelection(filename) {
    if (AppState.antigravityCreds.selectedFiles.has(filename)) {
        AppState.antigravityCreds.selectedFiles.delete(filename);
    } else {
        AppState.antigravityCreds.selectedFiles.add(filename);
    }
    AppState.antigravityCreds.updateBatchControls();
}
function toggleSelectAllAntigravity() {
    const checkbox = document.getElementById('selectAllAntigravityCheckbox');
    const checkboxes = document.querySelectorAll('.antigravityFile-checkbox');

    if (checkbox.checked) {
        checkboxes.forEach(cb => AppState.antigravityCreds.selectedFiles.add(cb.getAttribute('data-filename')));
    } else {
        AppState.antigravityCreds.selectedFiles.clear();
    }
    checkboxes.forEach(cb => cb.checked = checkbox.checked);
    AppState.antigravityCreds.updateBatchControls();
}
function batchAntigravityAction(action) { AppState.antigravityCreds.batchAction(action); }
function downloadAntigravityCred(filename) {
    fetch(`./creds/download/${filename}?mode=antigravity`, { headers: getAuthHeaders() })
        .then(r => r.ok ? r.blob() : Promise.reject())
        .then(blob => {
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            a.click();
            window.URL.revokeObjectURL(url);
            showStatus(`✅ 已下载: ${filename}`, 'success');
        })
        .catch(() => showStatus(`下载失败: ${filename}`, 'error'));
}
function deleteAntigravityCred(filename) {
    if (confirm(`确定要删除 ${filename} 吗？`)) {
        AppState.antigravityCreds.action(filename, 'delete');
    }
}
async function downloadAllAntigravityCreds() {
    try {
        const response = await fetch('./creds/download-all?mode=antigravity', { headers: getAuthHeaders() });
        if (response.ok) {
            const blob = await response.blob();
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `antigravity_credentials_${Date.now()}.zip`;
            a.click();
            window.URL.revokeObjectURL(url);
            showStatus('✅ 所有Antigravity凭证已打包下载', 'success');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    }
}

// 文件上传
function handleFileSelect(event) { AppState.uploadFiles.handleFileSelect(event); }
function removeFile(index) { AppState.uploadFiles.removeFile(index); }
function clearFiles() { AppState.uploadFiles.clearFiles(); }
function uploadFiles() { AppState.uploadFiles.upload(); }

function handleAntigravityFileSelect(event) { AppState.antigravityUploadFiles.handleFileSelect(event); }
function handleAntigravityFileDrop(event) {
    event.preventDefault();
    event.currentTarget.style.borderColor = '#007bff';
    event.currentTarget.style.backgroundColor = '#f8f9fa';
    AppState.antigravityUploadFiles.addFiles(Array.from(event.dataTransfer.files));
}
function removeAntigravityFile(index) { AppState.antigravityUploadFiles.removeFile(index); }
function clearAntigravityFiles() { AppState.antigravityUploadFiles.clearFiles(); }
function uploadAntigravityFiles() { AppState.antigravityUploadFiles.upload(); }

// 邮箱相关
// 辅助函数：根据文件名更新卡片中的邮箱显示
function updateEmailDisplay(filename, email, managerType = 'normal') {
    // 查找对应的凭证卡片
    const containerId = managerType === 'antigravity' ? 'antigravityCredsList' : 'credsList';
    const container = document.getElementById(containerId);
    if (!container) return false;

    // 通过 data-filename 找到对应的复选框，再找到其父卡片
    const checkbox = container.querySelector(`input[data-filename="${filename}"]`);
    if (!checkbox) return false;

    // 找到对应的 cred-card 元素
    const card = checkbox.closest('.cred-card');
    if (!card) return false;

    // 找到邮箱显示元素
    const emailDiv = card.querySelector('.cred-email');
    if (emailDiv) {
        emailDiv.textContent = email;
        emailDiv.style.color = '#666';
        emailDiv.style.fontStyle = 'normal';
        return true;
    }
    return false;
}

async function fetchUserEmail(filename) {
    try {
        showStatus('正在获取用户邮箱...', 'info');
        const response = await fetch(`./creds/fetch-email/${encodeURIComponent(filename)}`, {
            method: 'POST',
            headers: getAuthHeaders()
        });
        const data = await response.json();
        if (response.ok && data.user_email) {
            showStatus(`成功获取邮箱: ${data.user_email}`, 'success');
            // 直接更新卡片中的邮箱显示，不刷新整个列表
            updateEmailDisplay(filename, data.user_email, 'normal');
        } else {
            showStatus(data.message || '无法获取用户邮箱', 'error');
        }
    } catch (error) {
        showStatus(`获取邮箱失败: ${error.message}`, 'error');
    }
}

async function fetchAntigravityUserEmail(filename) {
    try {
        showStatus('正在获取用户邮箱...', 'info');
        const response = await fetch(`./creds/fetch-email/${encodeURIComponent(filename)}?mode=antigravity`, {
            method: 'POST',
            headers: getAuthHeaders()
        });
        const data = await response.json();
        if (response.ok && data.user_email) {
            showStatus(`成功获取邮箱: ${data.user_email}`, 'success');
            // 直接更新卡片中的邮箱显示，不刷新整个列表
            updateEmailDisplay(filename, data.user_email, 'antigravity');
        } else {
            showStatus(data.message || '无法获取用户邮箱', 'error');
        }
    } catch (error) {
        showStatus(`获取邮箱失败: ${error.message}`, 'error');
    }
}

async function verifyProjectId(filename) {
    try {
        // 显示加载状态
        showStatus('🔍 正在检验Project ID，请稍候...', 'info');

        const response = await fetch(`./creds/verify-project/${encodeURIComponent(filename)}`, {
            method: 'POST',
            headers: getAuthHeaders()
        });
        const data = await response.json();

        if (response.ok && data.success) {
            // 成功时显示绿色成功消息和Project ID
            const tierLine = data.subscription_tier ? `\nTier: ${data.subscription_tier}` : '';
            const creditLine = data.credit_amount !== undefined && data.credit_amount !== null
                ? `\n积分: ${data.credit_amount}`
                : '';
            const successMsg = `✅ 检验成功！\n文件: ${filename}\nProject ID: ${data.project_id}${tierLine}${creditLine}\n\n${data.message}`;
            showStatus(successMsg.replace(/\n/g, '<br>'), 'success');

            // 弹出成功提示
            showMessageModal('检验成功', `✅ 检验成功！\n\n文件: ${filename}\nProject ID: ${data.project_id}${tierLine}${creditLine}\n\n${data.message}`, 'success');

            await AppState.creds.refresh();
        } else {
            // 失败时显示红色错误消息
            const errorMsg = data.message || '检验失败';
            showStatus(`❌ ${errorMsg}`, 'error');
            showMessageModal('检验失败', `❌ 检验失败\n\n${errorMsg}`, 'error');
        }
    } catch (error) {
        const errorMsg = `检验失败: ${error.message}`;
        showStatus(`❌ ${errorMsg}`, 'error');
        showMessageModal('检验失败', `❌ ${errorMsg}`, 'error');
    }
}

async function verifyAntigravityProjectId(filename) {
    try {
        // 显示加载状态
        showStatus('🔍 正在检验Antigravity Project ID，请稍候...', 'info');

        const response = await fetch(`./creds/verify-project/${encodeURIComponent(filename)}?mode=antigravity`, {
            method: 'POST',
            headers: getAuthHeaders()
        });
        const data = await response.json();

        if (response.ok && data.success) {
            // 成功时显示绿色成功消息和Project ID
            const tierLine = data.subscription_tier ? `\nTier: ${data.subscription_tier}` : '';
            const creditLine = data.credit_amount !== undefined && data.credit_amount !== null
                ? `\n积分: ${data.credit_amount}`
                : '';
            const successMsg = `✅ 检验成功！\n文件: ${filename}\nProject ID: ${data.project_id}${tierLine}${creditLine}\n\n${data.message}`;
            showStatus(successMsg.replace(/\n/g, '<br>'), 'success');

            // 弹出成功提示
            showMessageModal('检验成功', `✅ Antigravity检验成功！\n\n文件: ${filename}\nProject ID: ${data.project_id}${tierLine}${creditLine}\n\n${data.message}`, 'success');

            await AppState.antigravityCreds.refresh();
        } else {
            // 失败时显示红色错误消息
            const errorMsg = data.message || '检验失败';
            showStatus(`❌ ${errorMsg}`, 'error');
            showMessageModal('检验失败', `❌ 检验失败\n\n${errorMsg}`, 'error');
        }
    } catch (error) {
        const errorMsg = `检验失败: ${error.message}`;
        showStatus(`❌ ${errorMsg}`, 'error');
        showMessageModal('检验失败', `❌ ${errorMsg}`, 'error');
    }
}

async function testCredential(filename) {
    try {
        // 显示加载状态
        showStatus('🧪 正在测试凭证，请稍候...', 'info');

        const response = await fetch(`./creds/test/${encodeURIComponent(filename)}`, {
            method: 'POST',
            headers: getAuthHeaders()
        });

        // 解析JSON响应
        const data = await response.json();

        if (response.status === 200) {
            // 凭证可用
            const successMsg = `✅ 测试成功！\n文件: ${filename}\n状态: ${data.message || '凭证可用'} (${data.status_code || 200})`;
            showStatus('✅ 测试成功！', 'success');
            showMessageModal('测试成功', successMsg, 'success');
            await AppState.creds.refresh();
        }
        else {
            // 其他错误 - 显示完整错误信息
            let errorDetails = `❌ 测试失败\n文件: ${filename}\n`;

            // 如果有完整的错误响应，添加到详情中
            if (data.error) {
                try {
                    // 尝试格式化JSON错误
                    const errorObj = JSON.parse(data.error);
                    errorDetails += `\n错误详情:\n${JSON.stringify(errorObj, null, 2)}`;
                } catch {
                    // 如果不是JSON，直接显示文本
                    errorDetails += `\n错误详情:\n${data.error}`;
                }
            } else {
                errorDetails += `错误码: ${data.status_code || response.status}`;
            }

            showStatus(`❌ 测试失败 - ${data.message || '错误码: ' + (data.status_code || response.status)}`, 'error');
            showMessageModal('测试失败', errorDetails, 'error');
        }
    } catch (error) {
        const errorMsg = `测试失败: ${error.message}`;
        showStatus(`❌ ${errorMsg}`, 'error');
        showMessageModal('测试失败', `❌ ${errorMsg}`, 'error');
    }
}

function requestAntigravityCredentialTest(filename) {
    return fetch(`./creds/test/${encodeURIComponent(filename)}?mode=antigravity`, {
        method: 'POST',
        headers: getAuthHeaders()
    });
}

async function testAntigravityCredential(filename) {
    try {
        // 显示加载状态
        showStatus('🧪 正在测试Antigravity凭证，请稍候...', 'info');

        const response = await requestAntigravityCredentialTest(filename);

        // 解析JSON响应
        const data = await response.json();

        if (response.status === 200) {
            // 凭证可用
            const successMsg = `✅ 测试成功！\n文件: ${filename}\n状态: ${data.message || 'Antigravity凭证可用'} (${data.status_code || 200})`;
            showStatus('✅ 测试成功！', 'success');
            showMessageModal('测试成功', successMsg, 'success');
            await AppState.antigravityCreds.refresh();
        }
        else {
            // 其他错误 - 显示完整错误信息
            let errorDetails = `❌ 测试失败\n文件: ${filename}\n`;

            // 如果有完整的错误响应，添加到详情中
            if (data.error) {
                try {
                    // 尝试格式化JSON错误
                    const errorObj = JSON.parse(data.error);
                    errorDetails += `\n错误详情:\n${JSON.stringify(errorObj, null, 2)}`;
                } catch {
                    // 如果不是JSON，直接显示文本
                    errorDetails += `\n错误详情:\n${data.error}`;
                }
            } else {
                errorDetails += `错误码: ${data.status_code || response.status}`;
            }

            showStatus(`❌ 测试失败 - ${data.message || '错误码: ' + (data.status_code || response.status)}`, 'error');
            showMessageModal('测试失败', errorDetails, 'error');
        }
    } catch (error) {
        const errorMsg = `测试失败: ${error.message}`;
        showStatus(`❌ ${errorMsg}`, 'error');
        showMessageModal('测试失败', `❌ ${errorMsg}`, 'error');
    }
}

async function batchTestAntigravityCredentials(button) {
    const manager = AppState.antigravityCreds;
    const filenames = [...manager.selectedFiles];
    if (button.disabled || !filenames.length) return;
    if (!confirm(`确定对选中的 ${filenames.length} 个凭证发送测试消息吗？\n测试成功会清除对应错误状态并重新启用凭证。`)) return;

    const label = button.textContent;
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    button.textContent = `测试中 0/${filenames.length}`;
    try {
        const messages = [];
        let passed = 0;
        let rateLimited = 0;
        const concurrency = 4;
        for (let offset = 0; offset < filenames.length; offset += concurrency) {
            const batchMessages = await Promise.all(filenames.slice(offset, offset + concurrency).map(async filename => {
                try {
                    const response = await requestAntigravityCredentialTest(filename);
                    const data = await response.json().catch(() => null);
                    if (response.status === 200 && data?.success) {
                        passed++;
                        return `✅ ${filename}（HTTP 200）`;
                    }
                    if (response.status === 429 && data?.success) {
                        rateLimited++;
                        return `⚠️ ${filename}（HTTP 429，凭证有效，当前限流）`;
                    }
                    const detail = data?.error || data?.detail || data?.message;
                    const reason = typeof detail === 'string' ? detail : JSON.stringify(detail);
                    return `❌ ${filename}（HTTP ${response.status}）${reason ? ` ${reason.slice(0, 600)}` : ''}`;
                } catch (error) {
                    return `❌ ${filename}（请求失败）${error.message}`;
                }
            }));
            messages.push(...batchMessages);
            button.textContent = `测试中 ${messages.length}/${filenames.length}`;
        }

        await manager.refresh();
        const failed = filenames.length - passed - rateLimited;
        const type = passed === filenames.length ? 'success' : failed === filenames.length ? 'error' : 'info';
        const counts = `通过 ${passed}，限流 ${rateLimited}，失败 ${failed}，共 ${filenames.length} 项`;
        showMessageModal('批量消息测试完成', `${counts}\n\n${escapeHtml(messages.join('\n'))}`, type);
    } finally {
        button.textContent = label;
        button.removeAttribute('aria-busy');
        manager.updateBatchControls();
    }
}

async function configurePreviewChannel(filename) {
    try {
        // 显示加载状态
        showStatus('🔧 正在配置Preview通道，请稍候...', 'info');

        const response = await fetch(`./creds/configure-preview/${encodeURIComponent(filename)}`, {
            method: 'POST',
            headers: getAuthHeaders()
        });

        const data = await response.json();

        if (response.ok && data.success) {
            // 配置成功
            const successMsg = `✅ 配置成功！\n文件: ${filename}\n状态: ${data.message}`;
            showStatus(successMsg.replace(/\n/g, '<br>'), 'success');
            showMessageModal('Preview通道配置成功', `✅ Preview通道配置成功！\n\n文件: ${filename}\n\n${data.message}\n\nSetting ID: ${data.setting_id || 'N/A'}\nBinding ID: ${data.binding_id || 'N/A'}`, 'success');

            // 刷新凭证列表
            await AppState.creds.refresh();
        } else {
            // 配置失败
            const errorMsg = data.message || '配置失败';
            const errorDetail = data.error || '';
            const step = data.step || '';

            let alertMsg = `❌ Preview通道配置失败\n\n文件: ${filename}\n\n${errorMsg}`;
            if (step) {
                alertMsg += `\n失败步骤: ${step}`;
            }
            if (errorDetail) {
                alertMsg += `\n\n错误详情: ${errorDetail}`;
            }

            showStatus(`❌ ${errorMsg}`, 'error');
            showMessageModal('Preview通道配置失败', alertMsg, 'error');
        }
    } catch (error) {
        const errorMsg = `配置Preview通道失败: ${error.message}`;
        showStatus(`❌ ${errorMsg}`, 'error');
        showMessageModal('配置Preview通道失败', `❌ ${errorMsg}`, 'error');
    }
}

function quotaPercentageValue(remainingFraction) {
    const remaining = Number(remainingFraction);
    if (!Number.isFinite(remaining)) return 0;
    return Math.min(100, Math.max(0, remaining * 100));
}

function formatQuotaPercentage(remainingFraction) {
    const percent = quotaPercentageValue(remainingFraction);
    const truncated = Math.trunc(percent * 100) / 100;
    return `${truncated.toFixed(2).replace(/\.?0+$/, '')}%`;
}

async function toggleAntigravityQuotaDetails(pathId) {
    const quotaDetails = document.getElementById('quota-' + pathId);
    if (!quotaDetails) return;

    // 切换显示状态
    const isShowing = quotaDetails.style.display === 'block';

    if (isShowing) {
        // 收起
        quotaDetails.style.display = 'none';
    } else {
        // 展开
        quotaDetails.style.display = 'block';

        const contentDiv = quotaDetails.querySelector('.cred-quota-content');
        const filename = contentDiv.getAttribute('data-filename');

        // 每次展开都重新加载数据
        if (filename) {
            contentDiv.innerHTML = '<div style="text-align: center; padding: 20px; color: #666;">📊 正在加载额度信息...</div>';

            try {
                const response = await fetch(`./creds/quota/${encodeURIComponent(filename)}?mode=antigravity`, {
                    method: 'GET',
                    headers: getAuthHeaders()
                });
                const data = await response.json();

                if (response.ok && data.success) {
                    // 成功时渲染美化的额度信息
                    const models = data.models || {};
                    const groups = data.groups || null;

                    // 实时付费档位（loadCodeAssist paidTier）：只陈述实时档位。
                    // paidTier 是订阅商品层字段，Starter Quota 是免费基础档的
                    // 正式名称；库内快照（DEFAULT 'pro'）不能作为「曾被降档」证据。
                    const paidTier = data.paid_tier || null;
                    let paidTierHTML = '';
                    if (paidTier && (paidTier.name || paidTier.id)) {
                        const ptName = escapeHtml(paidTier.name || paidTier.id);
                        const storedLabel = escapeHtml((paidTier.stored_tier || '').toUpperCase() || '未记录');
                        if (paidTier.kind === 'free') {
                            const conflictLine = paidTier.snapshot_conflict
                                ? `<br>库内快照为 ${storedLabel}，与实时档位不一致；该快照为导入默认值或旧判定结果，不能据此判断账号是否曾被降档。`
                                : '';
                            paidTierHTML = `<div style="margin-bottom: 15px; padding: 10px 12px; background: #eceff1; border: 1px solid #cfd8dc; border-left: 4px solid #546e7a; border-radius: 6px; font-size: 12px; color: #455a64;">实时档位：<b>${ptName}</b>（id=${escapeHtml(paidTier.id || '未记录')}）${conflictLine}</div>`;
                        } else if (paidTier.kind === 'paid') {
                            // Google AI Plus 与免费档同名（Antigravity Starter Quota），按 id 加产品前缀。
                            const productLabel = {
                                'g1-plus-tier': 'PLUS', 'g1-pro-tier': 'PRO',
                                'g1-ultra-tier': 'ULTRA', 'helium-tier': 'PRO',
                            }[String(paidTier.id || '').toLowerCase()];
                            const labelHTML = productLabel ? `<b>${productLabel}</b> · ` : '';
                            paidTierHTML = `<div style="margin-bottom: 15px; padding: 10px 12px; background: #f0f7f0; border: 1px solid #c8e6c9; border-left: 4px solid #2e7d32; border-radius: 6px; font-size: 12px; color: #2e7d32;">实时档位：${labelHTML}<b>${ptName}</b>（付费订阅有效）</div>`;
                        } else {
                            paidTierHTML = `<div style="margin-bottom: 15px; padding: 10px 12px; background: #f8f9fa; border: 1px solid #e9ecef; border-left: 4px solid #9e9e9e; border-radius: 6px; font-size: 12px; color: #616161;">实时档位：<b>${ptName}</b>（未能归类，仅作记录）</div>`;
                        }
                    }

                    // 分组额度（weekly/5h 窗口）区块——来自 retrieveUserQuotaSummary
                    let groupsHTML = '';
                    if (groups && groups.length > 0) {
                        groupsHTML += '<div style="margin-bottom: 15px;">';
                        for (const group of groups) {
                            const groupName = group.displayName || group.id || '分组';
                            groupsHTML += `
                                <div style="background: #f8f9fa; border-radius: 6px; padding: 10px 12px; margin-bottom: 8px; border: 1px solid #e9ecef;">
                                    <div style="font-weight: bold; font-size: 13px; color: #333; margin-bottom: 8px;" title="${group.description || ''}">📦 ${groupName}</div>
                                    <div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); gap: 8px;">
                            `;
                            for (const bucket of (group.buckets || [])) {
                                const remaining = bucket.remainingFraction != null ? bucket.remainingFraction : 0;
                                const remainingPct = quotaPercentageValue(remaining);
                                const remainingLabel = formatQuotaPercentage(remaining);
                                const usedPct = 100 - remainingPct;
                                const windowLabel = bucket.window === 'weekly' ? '每周限额' : (bucket.window === '5h' ? '5小时限额' : (bucket.displayName || bucket.bucketId || ''));
                                let resetLabel = '';
                                if (bucket.resetTime) {
                                    try {
                                        const d = new Date(bucket.resetTime);
                                        resetLabel = '🔄 ' + d.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
                                    } catch (e) { resetLabel = ''; }
                                }
                                let bucketColor = '#28a745';
                                if (remainingPct <= 10) bucketColor = '#dc3545';
                                else if (remainingPct <= 30) bucketColor = '#ffc107';
                                else if (remainingPct <= 50) bucketColor = '#17a2b8';
                                const usable = remainingPct > 0;
                                groupsHTML += `
                                    <div style="background: white; border-left: 4px solid ${bucketColor}; border-radius: 4px; padding: 6px 10px; box-shadow: 0 1px 2px rgba(0,0,0,0.08);">
                                        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
                                            <span style="font-size: 12px; color: #555;">${windowLabel}</span>
                                            <span style="font-size: 13px; font-weight: bold; color: ${bucketColor};">${remainingLabel}${usable ? '' : ' · 已用尽'}</span>
                                        </div>
                                        <div style="width: 100%; height: 6px; background-color: #e9ecef; border-radius: 3px; overflow: hidden; margin-bottom: 3px;">
                                            <div style="width: ${usedPct}%; height: 100%; background-color: ${bucketColor};"></div>
                                        </div>
                                        <div style="font-size: 10px; color: #888; text-align: right;" title="${bucket.description || ''}">${resetLabel}</div>
                                    </div>
                                `;
                            }
                            groupsHTML += '</div></div>';
                        }
                        groupsHTML += '</div>';
                    }

                    if (Object.keys(models).length === 0 && !groupsHTML) {
                        contentDiv.innerHTML = `
                            ${paidTierHTML}
                            <div style="text-align: center; padding: 20px; color: #999;">
                                <div style="font-size: 48px; margin-bottom: 10px;">📊</div>
                                <div>暂无额度信息</div>
                            </div>
                        `;
                    } else {
                        let quotaHTML = `
                            <div style="background: linear-gradient(135deg, #667eea 0%, #764ba2 100%); color: white; padding: 15px; border-radius: 8px 8px 0 0; margin: -10px -10px 15px -10px;">
                                <h4 style="margin: 0; font-size: 16px; display: flex; align-items: center; gap: 8px;">
                                    <span style="font-size: 20px;">📊</span>
                                    <span>额度信息详情</span>
                                </h4>
                                <div style="font-size: 12px; opacity: 0.9; margin-top: 5px;">文件: ${filename}</div>
                            </div>
                            ${paidTierHTML}
                            ${groupsHTML}
                            <div style="font-size: 12px; color: #888; margin-bottom: 6px;">各模型剩余额度（来自 fetchAvailableModels）：</div>
                            <div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); gap: 10px;">
                        `;

                        for (const [modelName, quotaData] of Object.entries(models)) {
                            // 后端返回的是剩余比例 (0-1)，不是绝对数量
                            const remainingFraction = quotaData.remaining || 0;
                            const resetTime = quotaData.resetTime || 'N/A';

                            // 计算已使用百分比（1 - 剩余比例）
                            const remainingPercentage = quotaPercentageValue(remainingFraction);
                            const remainingLabel = formatQuotaPercentage(remainingFraction);
                            const usedPercentage = 100 - remainingPercentage;

                            // 根据使用情况选择颜色
                            let percentageColor = '#28a745'; // 绿色：使用少
                            if (usedPercentage >= 90) percentageColor = '#dc3545'; // 红色：使用多
                            else if (usedPercentage >= 70) percentageColor = '#ffc107'; // 黄色：使用较多
                            else if (usedPercentage >= 50) percentageColor = '#17a2b8'; // 蓝色：使用中等

                            quotaHTML += `
                                <div style="background: white; border-left: 4px solid ${percentageColor}; border-radius: 4px; padding: 8px 10px; box-shadow: 0 1px 3px rgba(0,0,0,0.1);">
                                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                                        <div style="font-weight: bold; color: #333; font-size: 11px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; margin-right: 8px;" title="${modelName} - 剩余${remainingLabel} - ${resetTime}">
                                            ${modelName}
                                        </div>
                                        <div style="font-size: 13px; font-weight: bold; color: ${percentageColor}; white-space: nowrap;">
                                            ${remainingLabel}
                                        </div>
                                    </div>
                                    <div style="width: 100%; height: 8px; background-color: #e9ecef; border-radius: 4px; overflow: hidden; margin-bottom: 4px;">
                                        <div style="width: ${usedPercentage}%; height: 100%; background-color: ${percentageColor}; transition: width 0.3s ease;"></div>
                                    </div>
                                    <div style="font-size: 10px; color: #666; text-align: right;">
                                        ${resetTime !== 'N/A' ? '🔄 ' + resetTime : ''}
                                    </div>
                                </div>
                            `;
                        }

                        quotaHTML += '</div>';
                        contentDiv.innerHTML = quotaHTML;
                    }

                    // 详情面板的数据是实时的（后端已回写批量缓存）；
                    // 前端这里同步概览 state，并就地刷新该凭证行的内联额度条与顶部汇总条，
                    // 保证只有一个账号时详情、行内条、汇总三处数字一致。
                    const overviewState = AppState.antigravityQuotaOverview;
                    if (overviewState) {
                        overviewState.data[filename] = data;
                        const credCard = quotaDetails.closest('.cred-card');
                        const tierBadge = credCard?.querySelector('.cred-tier-badge');
                        if (tierBadge) tierBadge.outerHTML = buildCredentialTierBadge(credCard.dataset.storedTier, data);
                        const notice = credCard?.querySelector('.cred-tier-notice');
                        if (notice) notice.innerHTML = buildAntigravityTierSnapshotNotice(filename);
                        if (overviewState.selectedModel) {
                            const inlineBar = credCard ? credCard.querySelector('.quota-inline-bar') : null;
                            if (inlineBar) {
                                inlineBar.outerHTML = buildAntigravityQuotaOverviewInline(filename);
                            }
                            renderAntigravityQuotaSummary();
                        }
                    }

                    showStatus('✅ 成功加载额度信息', 'success');
                } else {
                    // 失败时显示错误
                    const errorMsg = data.error || '获取额度信息失败';
                    contentDiv.innerHTML = `
                        <div style="text-align: center; padding: 20px; color: #dc3545;">
                            <div style="font-size: 48px; margin-bottom: 10px;">❌</div>
                            <div style="font-weight: bold; margin-bottom: 5px;">获取额度信息失败</div>
                            <div style="font-size: 13px; color: #666;">${errorMsg}</div>
                        </div>
                    `;
                    showStatus(`❌ ${errorMsg}`, 'error');
                }
            } catch (error) {
                contentDiv.innerHTML = `
                    <div style="text-align: center; padding: 20px; color: #dc3545;">
                        <div style="font-size: 48px; margin-bottom: 10px;">❌</div>
                        <div style="font-weight: bold; margin-bottom: 5px;">网络错误</div>
                        <div style="font-size: 13px; color: #666;">${error.message}</div>
                    </div>
                `;
                showStatus(`❌ 获取额度信息失败: ${error.message}`, 'error');
            }
        }
    }
}

// =====================================================================
// 额度模型选择器（选中模型后列表页内联显示各凭证额度 + 顶部汇总条）
// =====================================================================
const ANTIGRAVITY_QUOTA_OVERVIEW_TTL_MS = 60 * 1000;
const ANTIGRAVITY_QUOTA_SAMPLE_SIZE = 10;

function antigravityQuotaOverviewVisibleFilenames() {
    // filteredData 是当前筛选条件下本页的凭证集合
    return Object.keys(AppState.antigravityCreds.filteredData || {});
}

async function fetchAntigravityQuotaBatch(filenames, force = false) {
    const response = await fetch('./creds/quota/batch', {
        method: 'POST',
        headers: getAuthHeaders(),
        body: JSON.stringify({ filenames, mode: 'antigravity', force })
    });
    const data = await response.json();
    if (!response.ok || !data.success) {
        throw new Error(data.detail || data.error || `批量获取额度失败 (HTTP ${response.status})`);
    }
    return data.results || {};
}

function computeAntigravityQuotaModelUnion() {
    const state = AppState.antigravityQuotaOverview;
    const union = new Set();
    for (const entry of Object.values(state.data)) {
        if (entry && entry.success) {
            for (const modelName of Object.keys(entry.models || {})) {
                union.add(modelName);
            }
        }
    }
    return Array.from(union).sort();
}

function rebuildAntigravityQuotaModelOptions(options = {}) {
    const select = document.getElementById('antigravityQuotaModelFilter');
    if (!select) return;
    const state = AppState.antigravityQuotaOverview;

    // 候选尚未就绪时显示加载中占位，避免用户点开看到空下拉框误以为没有额度
    if (options.loading && state.models.length === 0) {
        select.disabled = true;
        select.innerHTML = '<option value="">⏳ 正在加载模型列表...</option>';
        return;
    }

    select.disabled = false;
    state.models = computeAntigravityQuotaModelUnion();
    const previous = state.selectedModel || select.value || '';
    select.innerHTML = '<option value="">选择模型查看额度</option>' +
        state.models.map(name => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join('');
    if (previous && state.models.includes(previous)) {
        select.value = previous;
    }
}

function maybePreloadAntigravityQuotaModels() {
    // 凭证列表就绪后立即用前 N 个凭证取样预加载模型候选；
    // 失败时恢复占位，用户点开下拉框（onfocus）会自动重试。
    const state = AppState.antigravityQuotaOverview;
    if (state.modelsLoading || state.models.length > 0) return;
    const sample = antigravityQuotaOverviewVisibleFilenames().slice(0, ANTIGRAVITY_QUOTA_SAMPLE_SIZE);
    if (sample.length === 0) return;

    state.modelsLoading = true;
    rebuildAntigravityQuotaModelOptions({ loading: true });
    fetchAntigravityQuotaBatch(sample)
        .then(results => {
            Object.assign(state.data, results);
            state.fetchedAt = Date.now();
            rebuildAntigravityQuotaModelOptions();
            // 已选中模型时，取样数据可直接补上部分卡片的额度条
            if (state.selectedModel) {
                AppState.antigravityCreds.renderList();
                renderAntigravityQuotaSummary();
            }
        })
        .catch(() => {
            if (state.models.length === 0) {
                const select = document.getElementById('antigravityQuotaModelFilter');
                if (select) {
                    select.disabled = false;
                    select.innerHTML = '<option value="">选择模型查看额度（点击重试加载）</option>';
                }
            }
        })
        .finally(() => {
            state.modelsLoading = false;
        });
}

function ensureAntigravityQuotaModelOptions() {
    // onfocus 兜底：候选为空（含预加载失败）时自动重试
    maybePreloadAntigravityQuotaModels();
}

async function loadAntigravityQuotaOverview(force = false) {
    const state = AppState.antigravityQuotaOverview;
    if (!state.selectedModel || state.loading) return;

    const filenames = antigravityQuotaOverviewVisibleFilenames();
    if (filenames.length === 0) {
        showStatus('当前列表没有凭证', 'info');
        return;
    }

    // 缓存仍新鲜且覆盖当前可见凭证时，直接重渲染（切换模型零请求）
    const fresh = state.fetchedAt && (Date.now() - state.fetchedAt < ANTIGRAVITY_QUOTA_OVERVIEW_TTL_MS);
    const needFetch = force || !fresh || filenames.some(fn => !(fn in state.data));
    if (!needFetch) {
        AppState.antigravityCreds.renderList();
        renderAntigravityQuotaSummary();
        return;
    }

    state.loading = true;
    renderAntigravityQuotaSummary();
    showStatus(`⏳ 正在批量获取 ${filenames.length} 个凭证的额度信息...`, 'info');
    try {
        // force 时同时绕过后端进程内缓存，保证"刷新额度"拿到实时数据
        const results = await fetchAntigravityQuotaBatch(filenames, force);
        Object.assign(state.data, results);
        state.fetchedAt = Date.now();
        rebuildAntigravityQuotaModelOptions();
        AppState.antigravityCreds.renderList();
        renderAntigravityQuotaSummary();
        showStatus(`✅ 额度信息加载完成（${filenames.length} 个凭证）`, 'success');
    } catch (error) {
        renderAntigravityQuotaSummary();
        showStatus(`❌ ${error.message}`, 'error');
    } finally {
        state.loading = false;
    }
}

async function handleAntigravityQuotaModelChange() {
    const select = document.getElementById('antigravityQuotaModelFilter');
    if (!select) return;
    AppState.antigravityQuotaOverview.selectedModel = select.value;
    if (!select.value) {
        // 取消选择：直接去掉列表中的内联额度条与汇总条
        AppState.antigravityCreds.renderList();
        renderAntigravityQuotaSummary();
        return;
    }
    await loadAntigravityQuotaOverview();
}

function renderAntigravityQuotaSummary() {
    const container = document.getElementById('antigravityQuotaSummary');
    if (!container) return;
    const state = AppState.antigravityQuotaOverview;
    if (!state.selectedModel) {
        container.style.display = 'none';
        container.innerHTML = '';
        return;
    }

    const modelLabel = escapeHtml(state.selectedModel);
    const filenames = antigravityQuotaOverviewVisibleFilenames();
    const total = filenames.length;

    if (total === 0) {
        container.style.display = 'block';
        container.innerHTML = `
            <div style="display:flex;align-items:center;gap:8px;padding:8px 12px;margin:10px 0;background:#eef2ff;border:1px solid #c7d2fe;border-radius:6px;font-size:12px;color:#4338ca;">
                📊 ${modelLabel} 额度汇总：当前列表没有凭证
            </div>`;
        return;
    }

    if (state.loading) {
        container.style.display = 'block';
        container.innerHTML = `
            <div style="display:flex;align-items:center;gap:8px;padding:8px 12px;margin:10px 0;background:#eef2ff;border:1px solid #c7d2fe;border-radius:6px;font-size:12px;color:#4338ca;">
                ⏳ 正在获取 ${modelLabel} 在 ${total} 个凭证上的额度数据...
            </div>`;
        return;
    }

    // 聚合：平均剩余 + 账号分布（充足>50% / 紧张10~50% / 耗尽≤10% / 无数据 / 失败）
    let sum = 0, counted = 0;
    let full = 0, tight = 0, exhausted = 0, noData = 0, failed = 0, pending = 0;
    for (const fn of filenames) {
        const entry = state.data[fn];
        if (!entry) { pending++; continue; }
        if (!entry.success) { failed++; continue; }
        const modelData = (entry.models || {})[state.selectedModel];
        if (!modelData) { noData++; continue; }
        const remainingPct = quotaPercentageValue(modelData.remaining);
        sum += remainingPct;
        counted++;
        if (remainingPct <= 10) exhausted++;
        else if (remainingPct <= 50) tight++;
        else full++;
    }

    const avgLabel = counted > 0 ? formatQuotaPercentage(sum / counted / 100) : '—';
    const segments = [];
    const addSegment = (count, color, label) => {
        if (count > 0) {
            segments.push(`<span style="display:inline-block;height:100%;width:${(count / total * 100)}%;background-color:${color};" title="${label}: ${count} 个"></span>`);
        }
    };
    addSegment(full, '#28a745', '充足');
    addSegment(tight, '#ffc107', '紧张');
    addSegment(exhausted, '#dc3545', '耗尽');
    addSegment(noData, '#9e9e9e', '无额度数据');
    addSegment(failed, '#f8bbd0', '获取失败');
    addSegment(pending, '#dee2e6', '待加载');

    container.style.display = 'block';
    container.innerHTML = `
        <div style="padding:8px 12px;margin:10px 0;background:#eef2ff;border:1px solid #c7d2fe;border-radius:6px;">
            <div style="display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;font-size:12px;color:#333;">
                <span style="font-weight:bold;color:#4338ca;">📊 ${modelLabel} 额度汇总</span>
                <span>平均剩余 <strong style="font-size:14px;color:#4338ca;">${avgLabel}</strong></span>
                <span title="剩余>50%"><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#28a745;"></span> 充足 ${full}</span>
                <span title="剩余10%~50%"><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#ffc107;"></span> 紧张 ${tight}</span>
                <span title="剩余≤10%"><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#dc3545;"></span> 耗尽 ${exhausted}</span>
                ${noData > 0 ? `<span title="额度数据中没有此模型"><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#9e9e9e;"></span> 无数据 ${noData}</span>` : ''}
                ${failed > 0 ? `<span title="获取失败"><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#f8bbd0;"></span> 失败 ${failed}</span>` : ''}
                ${pending > 0 ? `<span title="尚未加载"><span style="display:inline-block;width:8px;height:8px;border-radius:50%;background:#dee2e6;"></span> 待加载 ${pending}</span>` : ''}
                <span style="color:#888;">（共 ${total} 个凭证，当前页）</span>
            </div>
            ${segments.length > 0 ? `<div style="display:flex;height:8px;background:#e9ecef;border-radius:4px;overflow:hidden;margin-top:6px;">${segments.join('')}</div>` : ''}
        </div>`;
}

function buildAntigravityTierSnapshotNotice(filename) {
    const entry = AppState.antigravityQuotaOverview.data[filename];
    const paidTier = entry && entry.paid_tier;
    if (!paidTier?.snapshot_conflict) return '';
    const name = escapeHtml(paidTier.name || paidTier.id);
    const stored = escapeHtml((paidTier.stored_tier || '').toUpperCase() || '未记录');
    const windows = quotaWindowSummary(entry.groups);
    return `<div class="quota-tier-notice" style="margin-top:6px;padding:4px 10px;background:#eceff1;border:1px solid #cfd8dc;border-radius:4px;font-size:11px;color:#455a64;">实时档位 ${name}；库内快照 ${stored} 与实时不一致。${windows}</div>`;
}

function buildAntigravityQuotaOverviewInline(filename) {
    const state = AppState.antigravityQuotaOverview;
    if (!state.selectedModel) return '';
    const modelLabel = escapeHtml(state.selectedModel);

    const entry = state.data[filename];
    if (!entry) {
        return `<div class="quota-inline-bar" style="display:flex;align-items:center;gap:8px;margin-top:6px;padding:4px 10px;background:#f8f9fa;border:1px dashed #ced4da;border-radius:4px;font-size:11px;color:#888;">⏳ ${modelLabel} 额度加载中...</div>`;
    }
    if (!entry.success) {
        const reason = escapeHtml(entry.error || '获取失败');
        return `<div class="quota-inline-bar" style="display:flex;align-items:center;gap:8px;margin-top:6px;padding:4px 10px;background:#fff5f5;border:1px solid #f5c6cb;border-radius:4px;font-size:11px;color:#dc3545;" title="${reason}">❌ ${modelLabel}: ${reason}</div>`;
    }
    const modelData = (entry.models || {})[state.selectedModel];
    if (!modelData) {
        return `<div class="quota-inline-bar" style="display:flex;align-items:center;gap:8px;margin-top:6px;padding:4px 10px;background:#f8f9fa;border:1px solid #e9ecef;border-radius:4px;font-size:11px;color:#999;" title="该凭证的额度数据中没有此模型">— ${modelLabel}: 无额度数据</div>`;
    }

    const remainingPct = quotaPercentageValue(modelData.remaining);
    const remainingLabel = formatQuotaPercentage(modelData.remaining);
    const usedPct = 100 - remainingPct;
    let color = '#28a745';
    if (remainingPct <= 10) color = '#dc3545';
    else if (remainingPct <= 30) color = '#ffc107';
    else if (remainingPct <= 50) color = '#17a2b8';
    const resetLabel = modelData.resetTime && modelData.resetTime !== 'N/A'
        ? ` · 🔄 ${escapeHtml(modelData.resetTime)}` : '';
    const exhausted = remainingPct <= 0;

    return `
        <div class="quota-inline-bar" style="display:flex;align-items:center;gap:8px;margin-top:6px;padding:4px 10px;background:#f8f9fa;border:1px solid #e9ecef;border-radius:4px;" title="${modelLabel} 剩余额度 ${remainingLabel}${resetLabel}">
            <span style="font-size:11px;color:#555;max-width:200px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${modelLabel}</span>
            <span style="flex:1;height:6px;background:#e9ecef;border-radius:3px;overflow:hidden;">
                <span style="display:block;height:100%;width:${usedPct}%;background-color:${color};transition:width 0.3s ease;"></span>
            </span>
            <span style="font-size:12px;font-weight:bold;color:${color};white-space:nowrap;">${remainingLabel}${exhausted ? ' · 已用尽' : ''}</span>
        </div>`;
}

// =====================================================================
// 查看报错详情
// =====================================================================
async function toggleErrorDetails(pathId) {
    await toggleErrorDetailsCommon(pathId, AppState.creds);
}

async function toggleAntigravityErrorDetails(pathId) {
    await toggleErrorDetailsCommon(pathId, AppState.antigravityCreds);
}

async function toggleErrorDetailsCommon(pathId, manager) {
    const errorDetails = document.getElementById('errors-' + pathId);
    if (!errorDetails) return;

    // 切换显示状态
    const isShowing = errorDetails.classList.toggle('show');

    if (isShowing) {
        const contentDiv = errorDetails.querySelector('.cred-content');
        const filename = contentDiv.getAttribute('data-filename');

        // 每次展开都重新加载数据
        if (filename) {
            contentDiv.innerHTML = '<div style="text-align: center; padding: 20px; color: #666;">⏳ 正在加载报错信息...</div>';

            try {
                const modeParam = manager.type === 'antigravity' ? 'mode=antigravity' : 'mode=geminicli';
                const response = await fetch(`./creds/errors/${encodeURIComponent(filename)}?${modeParam}`, {
                    method: 'GET',
                    headers: getAuthHeaders()
                });
                const data = await response.json();

                if (response.ok) {
                    const errorCodes = data.error_codes || [];
                    const errorMessages = data.error_messages || {};

                    if (errorCodes.length === 0) {
                        contentDiv.innerHTML = `
                            <div style="text-align: center; padding: 20px; color: #28a745;">
                                <div style="font-size: 48px; margin-bottom: 10px;">✅</div>
                                <div style="font-weight: bold;">无报错记录</div>
                                <div style="font-size: 12px; color: #666; margin-top: 8px;">该凭证运行正常</div>
                            </div>
                        `;
                    } else {
                        let errorHTML = '';

                        // 遍历所有错误码，从 errorMessages 对象中获取对应消息
                        errorCodes.forEach((errorCode) => {
                            const messageStr = errorMessages[errorCode] || '无详细信息';

                            // 提取核心错误消息和详细信息
                            let displayMsg = messageStr;
                            let detailsHtml = '';

                            try {
                                // 尝试解析 JSON 格式的 message
                                const parsedMsg = JSON.parse(messageStr);
                                if (parsedMsg.error) {
                                    // 显示核心错误信息
                                    if (parsedMsg.error.message) {
                                        displayMsg = parsedMsg.error.message;
                                    }

                                    // 如果有 details 字段，也显示出来
                                    if (parsedMsg.error.details && Array.isArray(parsedMsg.error.details)) {
                                        detailsHtml = '<div style="margin-top: 10px; padding-top: 10px; border-top: 1px dashed #ddd;">';
                                        detailsHtml += '<div style="font-size: 12px; color: #666; margin-bottom: 5px;">详细信息:</div>';

                                        parsedMsg.error.details.forEach((detail, idx) => {
                                            detailsHtml += '<div style="font-size: 12px; margin-left: 10px; margin-bottom: 5px;">';

                                            // 显示 @type
                                            if (detail['@type']) {
                                                const highlightedType = highlightHttpLinks(escapeHtml(detail['@type']));
                                                detailsHtml += `<div style="color: #007bff;">类型: ${highlightedType}</div>`;
                                            }

                                            // 显示 reason
                                            if (detail.reason) {
                                                detailsHtml += `<div style="color: #dc3545;">原因: ${escapeHtml(detail.reason)}</div>`;
                                            }

                                            // 显示 metadata（如 quotaResetTimeStamp）
                                            if (detail.metadata) {
                                                detailsHtml += '<div style="margin-left: 10px; margin-top: 3px;">';
                                                for (const [key, value] of Object.entries(detail.metadata)) {
                                                    const highlightedValue = highlightHttpLinks(escapeHtml(String(value)));
                                                    detailsHtml += `<div style="font-family: monospace; color: #333;">${escapeHtml(key)}: ${highlightedValue}</div>`;
                                                }
                                                detailsHtml += '</div>';
                                            }

                                            detailsHtml += '</div>';
                                        });

                                        detailsHtml += '</div>';
                                    }

                                    // 如果有 status 字段，也显示
                                    if (parsedMsg.error.status) {
                                        if (!detailsHtml) {
                                            detailsHtml = '<div style="margin-top: 10px; padding-top: 10px; border-top: 1px dashed #ddd;">';
                                        }
                                        detailsHtml += `<div style="font-size: 12px; color: #666;">状态: ${escapeHtml(parsedMsg.error.status)}</div>`;
                                        if (!parsedMsg.error.details) {
                                            detailsHtml += '</div>';
                                        }
                                    }
                                }
                            } catch (e) {
                                // 如果不是 JSON 格式，直接使用原始消息
                            }

                            // 对消息中的HTTP链接进行高亮处理
                            const highlightedMsg = highlightHttpLinks(escapeHtml(displayMsg));

                            errorHTML += `
                                <div style="padding: 12px; margin-bottom: 10px; border-left: 3px solid #dc3545; background-color: #f8f9fa;">
                                    <div style="font-weight: bold; color: #dc3545; margin-bottom: 8px;">错误码: ${errorCode}</div>
                                    <div style="line-height: 1.6; color: #333; white-space: pre-wrap; word-break: break-word;">
                                        ${highlightedMsg}
                                    </div>
                                    ${detailsHtml}
                                </div>
                            `;
                        });

                        contentDiv.innerHTML = errorHTML;
                    }

                    showStatus('✅ 成功加载报错信息', 'success');
                } else {
                    // 失败时显示错误
                    const errorMsg = data.detail || data.error || '获取报错信息失败';
                    contentDiv.innerHTML = `
                        <div style="text-align: center; padding: 20px; color: #dc3545;">
                            <div style="font-size: 48px; margin-bottom: 10px;">❌</div>
                            <div style="font-weight: bold;">加载失败</div>
                            <div style="font-size: 12px; margin-top: 8px;">${errorMsg}</div>
                        </div>
                    `;
                    showStatus(`❌ 获取报错信息失败: ${errorMsg}`, 'error');
                }
            } catch (error) {
                contentDiv.innerHTML = `
                    <div style="text-align: center; padding: 20px; color: #dc3545;">
                        <div style="font-size: 48px; margin-bottom: 10px;">❌</div>
                        <div style="font-weight: bold;">网络错误</div>
                        <div style="font-size: 12px; margin-top: 8px;">${error.message}</div>
                    </div>
                `;
                showStatus(`❌ 获取报错信息失败: ${error.message}`, 'error');
            }
        }
    }
}

// HTML转义函数
function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

// 高亮HTTP链接函数
function highlightHttpLinks(text) {
    // 匹配 http:// 或 https:// 开头的URL
    const urlRegex = /(https?:\/\/[^\s<>"]+)/gi;
    return text.replace(urlRegex, function(url) {
        return `<a href="${url}" target="_blank" style="color: #007bff; text-decoration: underline; word-break: break-all;" title="点击打开: ${url}">${url}</a>`;
    });
}

async function batchVerifyProjectIds() {
    const selectedFiles = Array.from(AppState.creds.selectedFiles);
    if (selectedFiles.length === 0) {
        showStatus('❌ 请先选择要检验的凭证', 'error');
        showMessageModal('提示', '请先选择要检验的凭证', 'error');
        return;
    }

    if (!confirm(`确定要批量检验 ${selectedFiles.length} 个凭证的Project ID吗？\n\n将并行检验以加快速度。`)) {
        return;
    }

    showStatus(`🔍 正在并行检验 ${selectedFiles.length} 个凭证，请稍候...`, 'info');

    // 并行执行所有检验请求
    const promises = selectedFiles.map(async (filename) => {
        try {
            const response = await fetch(`./creds/verify-project/${encodeURIComponent(filename)}`, {
                method: 'POST',
                headers: getAuthHeaders()
            });
            const data = await response.json();

            if (response.ok && data.success) {
                return {
                    success: true,
                    filename,
                    projectId: data.project_id,
                    creditAmount: data.credit_amount,
                    message: data.message
                };
            } else {
                return { success: false, filename, error: data.message || '失败' };
            }
        } catch (error) {
            return { success: false, filename, error: error.message };
        }
    });

    // 等待所有请求完成
    const results = await Promise.all(promises);

    // 统计结果
    let successCount = 0;
    let failCount = 0;
    const resultMessages = [];

    results.forEach(result => {
        if (result.success) {
            successCount++;
            const creditSuffix = result.creditAmount !== undefined && result.creditAmount !== null
                ? ` (积分: ${result.creditAmount})`
                : '';
            resultMessages.push(`✅ ${result.filename}: ${result.projectId}${creditSuffix}`);
        } else {
            failCount++;
            resultMessages.push(`❌ ${result.filename}: ${result.error}`);
        }
    });

    await AppState.creds.refresh();

    const summary = `批量检验完成！\n\n成功: ${successCount} 个\n失败: ${failCount} 个\n总计: ${selectedFiles.length} 个\n\n详细结果:\n${resultMessages.join('\n')}`;

    if (failCount === 0) {
        showStatus(`✅ 全部检验成功！成功检验 ${successCount}/${selectedFiles.length} 个凭证`, 'success');
        showMessageModal('批量检验完成', summary, 'success');
    } else if (successCount === 0) {
        showStatus(`❌ 全部检验失败！失败 ${failCount}/${selectedFiles.length} 个凭证`, 'error');
        showMessageModal('批量检验完成', summary, 'error');
    } else {
        showStatus(`⚠️ 批量检验完成：成功 ${successCount}/${selectedFiles.length} 个，失败 ${failCount} 个`, 'info');
        showMessageModal('批量检验完成', summary, 'info');
    }

    console.log(summary);
}

async function batchVerifyAntigravityProjectIds() {
    const selectedFiles = Array.from(AppState.antigravityCreds.selectedFiles);
    if (selectedFiles.length === 0) {
        showStatus('❌ 请先选择要检验的Antigravity凭证', 'error');
        showMessageModal('提示', '请先选择要检验的Antigravity凭证', 'error');
        return;
    }

    if (!confirm(`确定要批量检验 ${selectedFiles.length} 个Antigravity凭证的Project ID吗？\n\n将并行检验以加快速度。`)) {
        return;
    }

    showStatus(`🔍 正在并行检验 ${selectedFiles.length} 个Antigravity凭证，请稍候...`, 'info');

    // 并行执行所有检验请求
    const promises = selectedFiles.map(async (filename) => {
        try {
            const response = await fetch(`./creds/verify-project/${encodeURIComponent(filename)}?mode=antigravity`, {
                method: 'POST',
                headers: getAuthHeaders()
            });
            const data = await response.json();

            if (response.ok && data.success) {
                return {
                    success: true,
                    filename,
                    projectId: data.project_id,
                    creditAmount: data.credit_amount,
                    message: data.message
                };
            } else {
                return { success: false, filename, error: data.message || '失败' };
            }
        } catch (error) {
            return { success: false, filename, error: error.message };
        }
    });

    // 等待所有请求完成
    const results = await Promise.all(promises);

    // 统计结果
    let successCount = 0;
    let failCount = 0;
    const resultMessages = [];

    results.forEach(result => {
        if (result.success) {
            successCount++;
            const creditSuffix = result.creditAmount !== undefined && result.creditAmount !== null
                ? ` (积分: ${result.creditAmount})`
                : '';
            resultMessages.push(`✅ ${result.filename}: ${result.projectId}${creditSuffix}`);
        } else {
            failCount++;
            resultMessages.push(`❌ ${result.filename}: ${result.error}`);
        }
    });

    await AppState.antigravityCreds.refresh();

    const summary = `Antigravity批量检验完成！\n\n成功: ${successCount} 个\n失败: ${failCount} 个\n总计: ${selectedFiles.length} 个\n\n详细结果:\n${resultMessages.join('\n')}`;

    if (failCount === 0) {
        showStatus(`✅ 全部检验成功！成功检验 ${successCount}/${selectedFiles.length} 个Antigravity凭证`, 'success');
        showMessageModal('Antigravity批量检验完成', summary, 'success');
    } else if (successCount === 0) {
        showStatus(`❌ 全部检验失败！失败 ${failCount}/${selectedFiles.length} 个Antigravity凭证`, 'error');
        showMessageModal('Antigravity批量检验完成', summary, 'error');
    } else {
        showStatus(`⚠️ 批量检验完成：成功 ${successCount}/${selectedFiles.length} 个，失败 ${failCount} 个`, 'info');
        showMessageModal('Antigravity批量检验完成', summary, 'info');
    }

    console.log(summary);
}

async function batchConfigurePreview() {
    const selectedFiles = Array.from(AppState.creds.selectedFiles);
    if (selectedFiles.length === 0) {
        showStatus('❌ 请先选择要配置Preview的凭证', 'error');
        showMessageModal('提示', '请先选择要配置Preview的凭证', 'error');
        return;
    }

    if (!confirm(`确定要为 ${selectedFiles.length} 个凭证批量设置Preview通道吗？\n\n将并行配置以加快速度。`)) {
        return;
    }

    showStatus(`🔧 正在为 ${selectedFiles.length} 个凭证配置Preview通道，请稍候...`, 'info');

    // 并行执行所有配置请求
    const promises = selectedFiles.map(async (filename) => {
        try {
            const response = await fetch(`./creds/configure-preview/${encodeURIComponent(filename)}`, {
                method: 'POST',
                headers: getAuthHeaders()
            });
            const data = await response.json();

            if (response.ok && data.success) {
                return {
                    success: true,
                    filename,
                    message: data.message,
                    setting_id: data.setting_id,
                    binding_id: data.binding_id
                };
            } else {
                return {
                    success: false,
                    filename,
                    error: data.message || '配置失败',
                    step: data.step,
                    errorDetail: data.error
                };
            }
        } catch (error) {
            return { success: false, filename, error: error.message };
        }
    });

    // 等待所有请求完成
    const results = await Promise.all(promises);

    // 统计结果
    let successCount = 0;
    let failCount = 0;
    const resultMessages = [];

    results.forEach(result => {
        if (result.success) {
            successCount++;
            resultMessages.push(`✅ ${result.filename}: ${result.message || '配置成功'}`);
        } else {
            failCount++;
            const errorMsg = result.step ? `${result.error} (步骤: ${result.step})` : result.error;
            resultMessages.push(`❌ ${result.filename}: ${errorMsg}`);
        }
    });

    await AppState.creds.refresh();

    const summary = `批量配置Preview通道完成！\n\n成功: ${successCount} 个\n失败: ${failCount} 个\n总计: ${selectedFiles.length} 个\n\n详细结果:\n${resultMessages.join('\n')}`;

    if (failCount === 0) {
        showStatus(`✅ 全部配置成功！成功配置 ${successCount}/${selectedFiles.length} 个凭证的Preview通道`, 'success');
        showMessageModal('批量配置Preview通道完成', summary, 'success');
    } else if (successCount === 0) {
        showStatus(`❌ 全部配置失败！失败 ${failCount}/${selectedFiles.length} 个凭证`, 'error');
        showMessageModal('批量配置Preview通道完成', summary, 'error');
    } else {
        showStatus(`⚠️ 批量配置完成：成功 ${successCount}/${selectedFiles.length} 个，失败 ${failCount} 个`, 'info');
        showMessageModal('批量配置Preview通道完成', summary, 'info');
    }

    console.log(summary);
}


async function refreshAllEmails() {
    if (!confirm('确定要刷新所有凭证的用户邮箱吗？这可能需要一些时间。')) return;

    try {
        showStatus('正在刷新所有用户邮箱...', 'info');
        const response = await fetch('./creds/refresh-all-emails', {
            method: 'POST',
            headers: getAuthHeaders()
        });
        const data = await response.json();
        if (response.ok) {
            showStatus(`邮箱刷新完成：成功获取 ${data.success_count}/${data.total_count} 个邮箱地址`, 'success');
            await AppState.creds.refresh();
        } else {
            showStatus(data.message || '邮箱刷新失败', 'error');
        }
    } catch (error) {
        showStatus(`邮箱刷新网络错误: ${error.message}`, 'error');
    }
}

async function refreshAllAntigravityEmails() {
    if (!confirm('确定要刷新所有Antigravity凭证的用户邮箱吗？这可能需要一些时间。')) return;

    try {
        showStatus('正在刷新所有用户邮箱...', 'info');
        const response = await fetch('./creds/refresh-all-emails?mode=antigravity', {
            method: 'POST',
            headers: getAuthHeaders()
        });
        const data = await response.json();
        if (response.ok) {
            showStatus(`邮箱刷新完成：成功获取 ${data.success_count}/${data.total_count} 个邮箱地址`, 'success');
            await AppState.antigravityCreds.refresh();
        } else {
            showStatus(data.message || '邮箱刷新失败', 'error');
        }
    } catch (error) {
        showStatus(`邮箱刷新网络错误: ${error.message}`, 'error');
    }
}

async function deduplicateByEmail() {
    if (!confirm('确定要对凭证进行凭证一键去重吗？\n\n相同邮箱的凭证只保留一个，其他将被删除。\n此操作不可撤销！')) return;

    try {
        showStatus('正在进行凭证一键去重...', 'info');
        const response = await fetch('./creds/deduplicate-by-email', {
            method: 'POST',
            headers: getAuthHeaders()
        });
        const data = await response.json();
        if (response.ok) {
            const msg = `去重完成：删除 ${data.deleted_count} 个重复凭证，保留 ${data.kept_count} 个凭证（${data.unique_emails_count} 个唯一邮箱）`;
            showStatus(msg, 'success');
            await AppState.creds.refresh();
            
            // 显示详细信息
            if (data.duplicate_groups && data.duplicate_groups.length > 0) {
                let details = '去重详情：\n\n';
                data.duplicate_groups.forEach(group => {
                    details += `邮箱: ${group.email}\n保留: ${group.kept_file}\n删除: ${group.deleted_files.join(', ')}\n\n`;
                });
                console.log(details);
            }
        } else {
            showStatus(data.message || '去重失败', 'error');
        }
    } catch (error) {
        showStatus(`去重网络错误: ${error.message}`, 'error');
    }
}

async function deduplicateAntigravityByEmail() {
    if (!confirm('确定要对Antigravity凭证进行凭证一键去重吗？\n\n相同邮箱的凭证只保留一个，其他将被删除。\n此操作不可撤销！')) return;

    try {
        showStatus('正在进行凭证一键去重...', 'info');
        const response = await fetch('./creds/deduplicate-by-email?mode=antigravity', {
            method: 'POST',
            headers: getAuthHeaders()
        });
        const data = await response.json();
        if (response.ok) {
            const msg = `去重完成：删除 ${data.deleted_count} 个重复凭证，保留 ${data.kept_count} 个凭证（${data.unique_emails_count} 个唯一邮箱）`;
            showStatus(msg, 'success');
            await AppState.antigravityCreds.refresh();
            
            // 显示详细信息
            if (data.duplicate_groups && data.duplicate_groups.length > 0) {
                let details = '去重详情：\n\n';
                data.duplicate_groups.forEach(group => {
                    details += `邮箱: ${group.email}\n保留: ${group.kept_file}\n删除: ${group.deleted_files.join(', ')}\n\n`;
                });
                console.log(details);
            }
        } else {
            showStatus(data.message || '去重失败', 'error');
        }
    } catch (error) {
        showStatus(`去重网络错误: ${error.message}`, 'error');
    }
}

// =====================================================================
// WebSocket日志相关
// =====================================================================
function connectWebSocket() {
    const existingSocket = AppState.logWebSocket;
    if (existingSocket && (
        existingSocket.readyState === WebSocket.CONNECTING ||
        existingSocket.readyState === WebSocket.OPEN
    )) {
        showStatus(
            existingSocket.readyState === WebSocket.CONNECTING
                ? 'WebSocket正在连接'
                : 'WebSocket已经连接',
            'info'
        );
        return;
    }

    if (existingSocket) existingSocket.close();

    try {
        const wsPath = new URL('./logs/stream', window.location.href).href;
        const wsUrl = wsPath.replace(/^http/, 'ws');

        // 添加 token 认证参数
        const wsUrlWithAuth = `${wsUrl}?token=${encodeURIComponent(AppState.authToken)}`;

        document.getElementById('connectionStatusText').textContent = '连接中...';
        document.getElementById('logConnectionStatus').className = 'status info';

        const socket = new WebSocket(wsUrlWithAuth);
        AppState.logWebSocket = socket;

        socket.onopen = () => {
            if (AppState.logWebSocket !== socket) return;
            document.getElementById('connectionStatusText').textContent = '已连接';
            document.getElementById('logConnectionStatus').className = 'status success';
            showStatus('日志流连接成功', 'success');
            clearLogsDisplay();
        };

        socket.onmessage = (event) => {
            if (AppState.logWebSocket !== socket) return;
            const logLine = event.data;
            if (logLine.trim()) {
                AppState.allLogs.push(logLine);
                if (AppState.allLogs.length > 1000) {
                    AppState.allLogs = AppState.allLogs.slice(-1000);
                }
                filterLogs();
                if (document.getElementById('autoScroll').checked) {
                    const logContainer = document.getElementById('logContainer');
                    logContainer.scrollTop = logContainer.scrollHeight;
                }
            }
        };

        socket.onclose = () => {
            if (AppState.logWebSocket !== socket) return;
            AppState.logWebSocket = null;
            document.getElementById('connectionStatusText').textContent = '连接断开';
            document.getElementById('logConnectionStatus').className = 'status error';
            showStatus('日志流连接断开', 'info');
        };

        socket.onerror = (error) => {
            if (AppState.logWebSocket !== socket) return;
            document.getElementById('connectionStatusText').textContent = '连接错误';
            document.getElementById('logConnectionStatus').className = 'status error';
            showStatus('日志流连接错误: ' + error, 'error');
        };
    } catch (error) {
        showStatus('创建WebSocket连接失败: ' + error.message, 'error');
        document.getElementById('connectionStatusText').textContent = '连接失败';
        document.getElementById('logConnectionStatus').className = 'status error';
    }
}

function disconnectWebSocket() {
    if (AppState.logWebSocket) {
        AppState.logWebSocket.close();
        AppState.logWebSocket = null;
        document.getElementById('connectionStatusText').textContent = '未连接';
        document.getElementById('logConnectionStatus').className = 'status info';
        showStatus('日志流连接已断开', 'info');
    }
}

window.addEventListener('pagehide', disconnectWebSocket);

function clearLogsDisplay() {
    AppState.allLogs = [];
    AppState.filteredLogs = [];
    document.getElementById('logContent').textContent = '日志已清空，等待新日志...';
}

async function downloadLogs() {
    try {
        const response = await fetch('./logs/download', { headers: getAuthHeaders() });

        if (response.ok) {
            const contentDisposition = response.headers.get('Content-Disposition');
            let filename = 'gcli2api_logs.txt';
            if (contentDisposition) {
                const match = contentDisposition.match(/filename=(.+)/);
                if (match) filename = match[1];
            }

            const blob = await response.blob();
            const url = window.URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = filename;
            a.click();
            window.URL.revokeObjectURL(url);

            showStatus(`日志文件下载成功: ${filename}`, 'success');
        } else {
            const data = await response.json();
            showStatus(`下载日志失败: ${data.detail || data.error || '未知错误'}`, 'error');
        }
    } catch (error) {
        showStatus(`下载日志时网络错误: ${error.message}`, 'error');
    }
}

async function clearLogs() {
    try {
        const response = await fetch('./logs/clear', {
            method: 'POST',
            headers: getAuthHeaders()
        });

        const data = await response.json();

        if (response.ok) {
            clearLogsDisplay();
            showStatus(data.message, 'success');
        } else {
            showStatus(`清空日志失败: ${data.detail || data.error || '未知错误'}`, 'error');
        }
    } catch (error) {
        clearLogsDisplay();
        showStatus(`清空日志时网络错误: ${error.message}`, 'error');
    }
}

function filterLogs() {
    const filter = document.getElementById('logLevelFilter').value;
    AppState.currentLogFilter = filter;

    if (filter === 'all') {
        AppState.filteredLogs = [...AppState.allLogs];
    } else {
        AppState.filteredLogs = AppState.allLogs.filter(log => log.toUpperCase().includes(filter));
    }

    displayLogs();
}

function displayLogs() {
    const logContent = document.getElementById('logContent');
    if (AppState.filteredLogs.length === 0) {
        logContent.textContent = AppState.currentLogFilter === 'all' ?
            '暂无日志...' : `暂无${AppState.currentLogFilter}级别的日志...`;
    } else {
        logContent.textContent = AppState.filteredLogs.join('\n');
    }
}

// =====================================================================
// 环境变量凭证管理
// =====================================================================
async function checkEnvCredsStatus() {
    const loading = document.getElementById('envStatusLoading');
    const content = document.getElementById('envStatusContent');

    try {
        loading.style.display = 'block';
        content.classList.add('hidden');

        const response = await fetch('./auth/env-creds-status', { headers: getAuthHeaders() });
        const data = await response.json();

        if (response.ok) {
            const envVarsList = document.getElementById('envVarsList');
            envVarsList.textContent = Object.keys(data.available_env_vars).length > 0
                ? Object.keys(data.available_env_vars).join(', ')
                : '未找到GCLI_CREDS_*环境变量';

            const autoLoadStatus = document.getElementById('autoLoadStatus');
            autoLoadStatus.textContent = data.auto_load_enabled ? '✅ 已启用' : '❌ 未启用';
            autoLoadStatus.style.color = data.auto_load_enabled ? '#28a745' : '#dc3545';

            document.getElementById('envFilesCount').textContent = `${data.existing_env_files_count} 个文件`;

            const envFilesList = document.getElementById('envFilesList');
            envFilesList.textContent = data.existing_env_files.length > 0
                ? data.existing_env_files.join(', ')
                : '无';

            content.classList.remove('hidden');
            showStatus('环境变量状态检查完成', 'success');
        } else {
            showStatus(`获取环境变量状态失败: ${data.detail || data.error || '未知错误'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    } finally {
        loading.style.display = 'none';
    }
}

async function loadEnvCredentials() {
    try {
        showStatus('正在从环境变量导入凭证...', 'info');

        const response = await fetch('./auth/load-env-creds', {
            method: 'POST',
            headers: getAuthHeaders()
        });

        const data = await response.json();

        if (response.ok) {
            if (data.loaded_count > 0) {
                showStatus(`✅ 成功导入 ${data.loaded_count}/${data.total_count} 个凭证文件`, 'success');
                setTimeout(() => checkEnvCredsStatus(), 1000);
            } else {
                showStatus(`⚠️ ${data.message}`, 'info');
            }
        } else {
            showStatus(`导入失败: ${data.detail || data.error || '未知错误'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    }
}

async function clearEnvCredentials() {
    if (!confirm('确定要清除所有从环境变量导入的凭证文件吗？\n这将删除所有文件名以 "env-" 开头的认证文件。')) {
        return;
    }

    try {
        showStatus('正在清除环境变量凭证文件...', 'info');

        const response = await fetch('./auth/env-creds', {
            method: 'DELETE',
            headers: getAuthHeaders()
        });

        const data = await response.json();

        if (response.ok) {
            showStatus(`✅ 成功删除 ${data.deleted_count} 个环境变量凭证文件`, 'success');
            setTimeout(() => checkEnvCredsStatus(), 1000);
        } else {
            showStatus(`清除失败: ${data.detail || data.error || '未知错误'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    }
}

// =====================================================================
// 配置管理
// =====================================================================

function switchConfigTab(category, focus = false) {
    const section = document.getElementById('configSection');
    const target = document.getElementById(`config-tab-${category}`);
    if (!section || !target || !section.contains(target)) return;

    section.querySelectorAll('.config-category-tab').forEach(tab => {
        const selected = tab === target;
        tab.setAttribute('aria-selected', String(selected));
        tab.tabIndex = selected ? 0 : -1;
        document.getElementById(tab.getAttribute('aria-controls')).hidden = !selected;
    });
    if (focus) target.focus({ preventScroll: true });
    // Each category starts below the persistent toolbar in its own scroll area.
    const form = document.getElementById('configForm');
    if (form) form.scrollTop = 0;
}

function handleConfigTabKeydown(event) {
    const tabs = [...event.currentTarget.parentElement.querySelectorAll('[role="tab"]')];
    const index = tabs.indexOf(event.currentTarget);
    let next;
    if (event.key === 'ArrowRight') next = (index + 1) % tabs.length;
    else if (event.key === 'ArrowLeft') next = (index - 1 + tabs.length) % tabs.length;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = tabs.length - 1;
    else return;
    event.preventDefault();
    switchConfigTab(tabs[next].id.replace('config-tab-', ''), true);
}

const accountUsageFields = {
    requests_per_minute: 'antigravityAccountRequestsPerMinute',
    requests_per_hour: 'antigravityAccountRequestsPerHour',
    generated_tokens_per_minute: 'antigravityAccountTokensPerMinute',
    generated_tokens_per_hour: 'antigravityAccountTokensPerHour',
};

const pacingIntervalFields = {
    antigravity_pacing_min_interval_seconds: 'antigravityPacingMinIntervalSeconds',
    antigravity_pacing_max_interval_seconds: 'antigravityPacingMaxIntervalSeconds',
};

async function loadConfig() {
    const loading = document.getElementById('configLoading');
    const form = document.getElementById('configForm');

    try {
        loading.style.display = 'block';
        form.classList.add('hidden');

        const response = await fetch('./config/get', { headers: getAuthHeaders() });
        const data = await response.json();

        if (response.ok) {
            AppState.currentConfig = data.config;
            AppState.webhookSource = data.webhook_source;
            AppState.captureSchema = data.capture_schema || {};
            AppState.accountUsageDefaults = data.account_usage_defaults;
            AppState.envLockedFields = new Set(data.env_locked || []);

            populateConfigForm();
            window.refreshCompatibilitySummary?.();
            form.classList.remove('hidden');
            showStatus('配置加载成功', 'success');
        } else {
            showStatus(`加载配置失败: ${data.detail || data.error || '未知错误'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    } finally {
        loading.style.display = 'none';
    }
}

async function openAccountPromptFusion(filename) {
    const dialog = createAntigravityWarmupDialog('账号提示词融合');
    dialog.innerHTML = `
        <form class="proxy-policy-form">
            <div class="proxy-dialog-head"><h3>提示词融合</h3><button type="button" class="proxy-dialog-close" aria-label="关闭">×</button></div>
            <p class="proxy-dialog-copy">${escapeHtml(filename)}</p>
            <div class="proxy-dialog-field"><label for="accountPromptFusionMode">该账号的融合方式</label>
                <select id="accountPromptFusionMode" disabled><option value="inherit">跟随全局</option><option value="on">单独开启</option><option value="off">单独关闭</option></select>
            </div>
            <p class="proxy-dialog-copy" data-fusion-status role="status">正在读取设置…</p>
            <p class="proxy-dialog-copy">账号设置优先于全局。首次融合使用当前账号模型并计入用量，相同输入缓存 24 小时。</p>
            <div class="proxy-dialog-actions"><button type="submit" class="batch-btn batch-enable" disabled>保存</button><button type="button" class="batch-btn" data-fusion-cancel>取消</button></div>
        </form>`;
    const select = dialog.querySelector('select');
    const save = dialog.querySelector('[type="submit"]');
    const status = dialog.querySelector('[data-fusion-status]');
    const endpoint = `./config/prompt-fusion/account/${encodeURIComponent(filename)}`;
    dialog.querySelector('.proxy-dialog-close').addEventListener('click', () => dialog.close());
    dialog.querySelector('[data-fusion-cancel]').addEventListener('click', () => dialog.close());
    dialog.querySelector('form').addEventListener('submit', async event => {
        event.preventDefault();
        save.disabled = true;
        select.disabled = true;
        try {
            const response = await fetch(endpoint, { method: 'PUT', headers: getAuthHeaders(), body: JSON.stringify({mode: select.value}) });
            await readJsonResponse(response, '保存提示词融合设置失败');
            showStatus('该账号的提示词融合设置已保存', 'success');
            dialog.close();
        } catch (error) {
            status.textContent = error.message;
            save.disabled = false;
            select.disabled = false;
        }
    });
    dialog.showModal();
    try {
        const response = await fetch(endpoint, { headers: getAuthHeaders() });
        const data = await readJsonResponse(response, '读取提示词融合设置失败');
        select.value = data.mode;
        status.textContent = `当前全局：${data.global_enabled ? '开启' : '关闭'}。选择后点击保存，仅修改此账号。`;
        select.disabled = false;
        save.disabled = false;
    } catch (error) {
        status.textContent = `${error.message}；请关闭后重试，原设置未改变。`;
    }
}

function populateConfigForm() {
    const c = AppState.currentConfig;
    document.getElementById('promptFusionEnabled').checked = c.prompt_fusion_enabled === true;

    setConfigField('host', c.host || '0.0.0.0');
    setConfigField('port', c.port || 7861);
    setConfigField('configApiPassword', c.api_password || '');
    setConfigField('configPanelPassword', c.panel_password || '');
    setConfigField('configPassword', c.password ?? '');
    setConfigField('credentialsDir', c.credentials_dir || '');
    setConfigField('codeAssistEndpoint', c.code_assist_endpoint || '');
    setConfigField('oauthProxyUrl', c.oauth_proxy_url || '');
    setConfigField('googleapisProxyUrl', c.googleapis_proxy_url || '');
    setConfigField('resourceManagerApiUrl', c.resource_manager_api_url || '');
    setConfigField('serviceUsageApiUrl', c.service_usage_api_url || '');
    setConfigField('antigravityApiUrl', c.antigravity_api_url || '');

    setConfigField('remoteImageInlineMode', c.remote_image_inline_mode || 'all');
    setConfigField('remoteImageInlineIps', (c.remote_image_inline_ips || []).join('\n'));
    const inlineTrustField = document.getElementById('remoteImageInlineTrustForwarded');
    if (inlineTrustField) {
        inlineTrustField.checked = Boolean(c.remote_image_inline_trust_forwarded);
        inlineTrustField.disabled = AppState.envLockedFields.has('remote_image_inline_trust_forwarded');
        inlineTrustField.classList.toggle('env-locked', inlineTrustField.disabled);
    }

    document.getElementById('autoBanEnabled').checked = Boolean(c.auto_ban_enabled);
    setConfigField('autoBanErrorCodes', (c.auto_ban_error_codes || []).join(','));
    setConfigField('callsPerRotation', c.calls_per_rotation || 10);

    document.getElementById('retry429Enabled').checked = Boolean(c.retry_429_enabled);
    setConfigField('textAccountRetryStatusCodes', (c.text_account_retry_status_codes ?? [429, 502, 503]).join(','));
    setConfigField('retry429MaxRetries', c.retry_429_max_retries ?? 5);
    setConfigField('retry429Interval', c.retry_429_interval || 0.1);
    setConfigField('antigravityRelayHoldSeconds', c.antigravity_relay_hold_seconds ?? 60);
    renderRelayFailures(c.relay_failures);

    document.getElementById('compatibilityModeEnabled').checked = Boolean(c.compatibility_mode_enabled);
    document.getElementById('returnThoughtsToFrontend').checked = Boolean(c.return_thoughts_to_frontend !== false);
    const thinkingPolicyField = document.getElementById('modelThinkingPolicy');
    if (thinkingPolicyField) {
        thinkingPolicyField.value = c.model_thinking_policy || 'auto';
        thinkingPolicyField.disabled = AppState.envLockedFields.has('model_thinking_policy');
        thinkingPolicyField.classList.toggle('env-locked', thinkingPolicyField.disabled);
    }
    document.getElementById('antigravitySwitchCredentialEnabled').checked = Boolean(c.antigravity_switch_credential_enabled);
    document.getElementById('antigravity403RecheckEnabled').checked = Boolean(c.antigravity_403_recheck_enabled !== false);
    document.getElementById('sensitiveWordReplaceEnabled').checked = Boolean(c.sensitive_word_replace_enabled);
    setConfigField('sensitiveWordReplaceRules', c.sensitive_word_replace_rules || '');
    setConfigField('sensitiveWordFilterMode', c.sensitive_word_filter_mode || 'rewrite');
    setConfigField('systemPromptAppend', c.system_prompt_append || '');
    for (const [id, key] of [
        ['antigravitySystemPromptEnabled', 'antigravity_system_prompt_enabled'],
        ['antigravitySystemAsUserEnabled', 'antigravity_system_as_user_enabled'],
        ['antigravityOfficialToolAlignmentEnabled', 'antigravity_official_tool_alignment_enabled'],
    ]) {
        const field = document.getElementById(id);
        if (field) {
            field.checked = c[key] !== false;
            field.disabled = AppState.envLockedFields.has(key);
            field.classList.toggle('env-locked', field.disabled);
            field.title = field.disabled ? '由环境变量控制' : '';
        }
    }
    const obfuscationMode = document.getElementById('antigravitySystemObfuscationMode');
    if (obfuscationMode) {
        obfuscationMode.value = c.antigravity_system_obfuscation_mode || 'off';
        obfuscationMode.disabled = AppState.envLockedFields.has('antigravity_system_obfuscation_mode') || AppState.envLockedFields.has('antigravity_system_vowel_obfuscation_enabled');
        obfuscationMode.classList.toggle('env-locked', obfuscationMode.disabled);
        obfuscationMode.title = obfuscationMode.disabled ? '由环境变量控制' : '';
        syncSystemObfuscationChoice();
        resetSystemVowelPreview();
    }
    const keywordPreset = document.getElementById('sensitiveWordUseDefaultKeywords');
    if (keywordPreset) keywordPreset.checked = c.sensitive_word_use_default_keywords !== false;

    setConfigField('antiTruncationMaxAttempts', c.anti_truncation_max_attempts || 3);
    setConfigField('antigravity403RecheckInterval', c.antigravity_403_recheck_interval || 3600);
    setConfigField('antigravityModelFallbackChain', c.antigravity_model_fallback_chain || '');
    setConfigField('antigravityTtftFallbackSeconds', c.antigravity_ttft_fallback_seconds ?? 30);
    setConfigField('antigravityHubVersion', c.antigravity_hub_version || '');
    setConfigField('antigravityHubCl', c.antigravity_hub_cl || '');
    document.getElementById('antigravityPacingEnabled').checked = Boolean(c.antigravity_pacing_enabled !== false);
    setConfigField('antigravityPacingBaseMs', c.antigravity_pacing_base_ms ?? 80);
    for (const [key, id] of Object.entries(pacingIntervalFields)) {
        setConfigField(id, c[key] ?? 0);
    }
    setConfigField('antigravityPacingJitterPct', c.antigravity_pacing_jitter_pct ?? 50);
    setConfigField('antigravityPacingConcurrency', c.antigravity_pacing_concurrency ?? 15);
    setConfigField('antigravityPacingSlotWaitSeconds', c.antigravity_pacing_slot_wait_seconds ?? 30);
    document.getElementById('antigravityFleetEnabled').checked = c.antigravity_fleet_enabled === true;
    setConfigField('antigravityFleetInflight', c.antigravity_fleet_inflight ?? 0);
    setConfigField('antigravityFleetRpm', c.antigravity_fleet_rpm ?? 0);
    setConfigField('antigravityFleetWaitSeconds', c.antigravity_fleet_wait_seconds ?? 60);
    document.getElementById('antigravityDormantEnabled').checked = c.antigravity_dormant_enabled === true;
    setConfigField('antigravityDormantHours', c.antigravity_dormant_hours ?? 6);
    const accountUsage = c.antigravity_account_usage ?? {};
    document.getElementById('antigravityAccountUsageEnabled').checked = accountUsage.enabled === true;
    for (const [key, id] of Object.entries(accountUsageFields)) {
        setConfigField(id, accountUsage[key] ?? 0);
    }
    const accountUsagePreset = document.getElementById('accountUsagePreset');
    if (accountUsagePreset) accountUsagePreset.disabled = !AppState.accountUsageDefaults;
    document.getElementById('antigravityQuotaGuardEnabled').checked = Boolean(c.antigravity_quota_guard_enabled !== false);
    setConfigField('antigravityQuotaGuardThreshold', c.antigravity_quota_guard_threshold ?? 0.05);

    setConfigField('keepaliveUrl', c.keepalive_url || '');
    setConfigField('keepaliveInterval', c.keepalive_interval || 60);
    setConfigField('dingtalkWebhookUrl', c.dingtalk_webhook_url || '');
    const webhookSource = document.getElementById('dingtalkWebhookSource');
    if (webhookSource) {
        const source = AppState.webhookSource === 'postgresql' ? 'PostgreSQL 保存值' :
            AppState.webhookSource === 'mysql' ? 'MySQL 保存值' :
            AppState.webhookSource === 'sqlite' ? 'SQLite 保存值' :
            AppState.webhookSource === 'environment' ? 'Compose / 环境变量' : '未配置';
        webhookSource.textContent = `当前来源：${source}${!c.dingtalk_webhook_url ? '（空）' : ''}`;
    }
    setConfigField('dingtalkAlertStatusCodes', (c.dingtalk_alert_status_codes || []).join(','));
    setConfigField('dingtalkAlertWindowMinutes', c.dingtalk_alert_window_minutes ?? 5);
    setConfigField('dingtalkAlertThreshold', c.dingtalk_alert_threshold ?? 3);
    setConfigField('dingtalkAlertCooldownMinutes', c.dingtalk_alert_cooldown_minutes ?? 30);
    setConfigField('dingtalkAlertTemplate', c.dingtalk_alert_template || '');
    setConfigField('dingtalkAllAccountsAlertCooldownMinutes', c.dingtalk_all_accounts_alert_cooldown_minutes ?? 60);
    setConfigField('dingtalkAllAccountsAlertTemplate', c.dingtalk_all_accounts_alert_template || '');
    const frequencyAlert = document.getElementById('dingtalkAlertEnabled');
    if (frequencyAlert) frequencyAlert.checked = Boolean(c.dingtalk_alert_enabled);
    const allAccountsAlert = document.getElementById('dingtalkAllAccountsAlertEnabled');
    if (allAccountsAlert) allAccountsAlert.checked = c.dingtalk_all_accounts_alert_enabled !== false;
    setConfigField('callRecordsRetentionDays', c.call_records_retention_days || 30);
    renderCaptureSettings();

    // 配置加载/保存后，同步 Refresh Token 导入面板的代理地址
    syncAntigravityRefreshTokenProxy();
}

function renderCaptureSettings() {
    const container = document.getElementById('requestCaptureSettings');
    if (!container) return;
    const schema = AppState.captureSchema || {};
    const labels = { attempts: '上游尝试与最终结果', features: '请求特征', normal: '普通请求正文', errors: '异常证据与成功对照' };
    const controls = keys => keys.map(key => {
        const field = schema[key];
        const id = `capture-${key}`;
        const value = AppState.currentConfig[key] ?? field.default;
        const locked = AppState.envLockedFields.has(key);
        const input = field.type === 'boolean'
            ? `<input id="${id}" type="checkbox" ${value ? 'checked' : ''} ${locked ? 'disabled' : ''}>`
            : `<input id="${id}" class="config-input" type="number" min="${field.min}" max="${field.max}" step="1" value="${_cmEscape(value)}" ${locked ? 'disabled' : ''}>`;
        return `<div class="form-group"><label for="${id}">${_cmEscape(field.label)}${locked ? '（环境变量锁定）' : ''}${input}</label></div>`;
    }).join('');
    const policyKeys = Object.keys(schema).filter(key => Object.keys(labels).some(name => key.startsWith(`request_capture_${name}_`)));
    const commonKeys = Object.keys(schema).filter(key => !policyKeys.includes(key));
    const grid = 'display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,250px),1fr));gap:12px;';
    container.innerHTML = `<h4>请求证据采集</h4>
        <p class="config-note">各类证据独立限制容量与保留时间，先达到的限制优先生效。容量满后淘汰最旧分段；空间不足暂停写入。修改后点击页面的保存按钮。</p>
        <div style="${grid}">${controls(commonKeys)}</div>
        ${Object.entries(labels).map(([name, label]) => `<fieldset style="margin:12px 0;padding:12px;min-width:0;"><legend>${label}</legend>
            <div style="${grid}">${controls(policyKeys.filter(key => key.startsWith(`request_capture_${name}_`)))}</div></fieldset>`).join('')}
        <button type="button" class="config-action-button" onclick="refreshCaptureStatus(this)">刷新容量与丢弃状态</button>
        <div id="captureStorageStatus" role="status" aria-live="polite"></div>
        <h4>导出排查证据</h4>
        <p class="config-note">填写采集 ID，或填写完整凭证文件名。单次导出有大小与条数限制，不包含认证请求头。</p>
        <div style="${grid}">
            <div class="form-group"><label for="captureExportRequestId">采集 ID<input id="captureExportRequestId" class="config-input" maxlength="256"></label></div>
            <div class="form-group"><label for="captureExportAccount">凭证文件名<input id="captureExportAccount" class="config-input" maxlength="256" placeholder="ag_….json"></label></div>
            <div class="form-group"><label for="captureExportSince">起始时间（本地时间）<input id="captureExportSince" class="config-input" type="datetime-local"></label></div>
        </div>
        <button type="button" class="config-action-button" onclick="exportCaptureFromSettings(this)">下载证据包</button>`;
}

async function refreshCaptureStatus(button) {
    if (button) button.disabled = true;
    const target = document.getElementById('captureStorageStatus');
    try {
        const response = await fetch('./call-monitor/capture/status', { headers: getAuthHeaders(), cache: 'no-store' });
        const data = await readJsonResponse(response, '读取采集状态失败');
        const labels = { attempts: '尝试与结果', features: '请求特征', normal: '普通正文', errors: '异常证据' };
        const entries = Object.entries(data.policies || {}).map(([name, info]) =>
            `<li>${labels[name] || _cmEscape(name)}：${info.enabled ? '开启' : '关闭'}，已用 ${(info.disk_bytes / 1048576).toFixed(2)} / ${(info.max_bytes / 1048576).toFixed(0)} MiB，最长保留 ${info.retention_hours} 小时</li>`).join('');
        const dropped = Object.entries(data.dropped || {}).map(([reason, count]) => `${reason}: ${count}`).join('；');
        if (target) target.innerHTML = `<p>总开关：${data.enabled ? '开启' : '关闭'}</p><ul>${entries}</ul><p>丢弃与恢复计数：${_cmEscape(dropped || '暂无')}。</p>`;
    } catch (error) {
        if (target) target.textContent = error.message;
    } finally {
        if (button) button.disabled = false;
    }
}

async function exportCaptureFromSettings(button) {
    const params = {};
    const requestId = document.getElementById('captureExportRequestId')?.value.trim();
    const account = document.getElementById('captureExportAccount')?.value.trim();
    const since = document.getElementById('captureExportSince')?.value;
    if (requestId) params.request_id = requestId;
    if (account) params.credential_name = account;
    if (since) params.since = String(new Date(since).getTime() / 1000);
    if (!requestId && !account) return showStatus('请填写采集 ID 或凭证文件名', 'error');
    return downloadCaptureEvidence(params, button);
}

async function downloadCaptureEvidence(params, button) {
    if (button) button.disabled = true;
    try {
        const response = await fetch(`./call-monitor/capture/export?${new URLSearchParams(params)}`, { headers: getAuthHeaders(), cache: 'no-store' });
        if (!response.ok) throw new Error((await response.json()).detail || '导出失败');
        const blob = await response.blob();
        const url = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = url;
        link.download = 'request-evidence.json';
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        showStatus('证据包已下载；请查看包内截断与保留状态', 'success');
    } catch (error) {
        showStatus(error.message, 'error');
    } finally {
        if (button) button.disabled = false;
    }
}

function setConfigField(fieldId, value) {
    const field = document.getElementById(fieldId);
    if (field) {
        field.value = value;
        const configKey = fieldId.replace(/([A-Z])/g, '_$1').toLowerCase();
        if (AppState.envLockedFields.has(configKey)) {
            field.disabled = true;
            field.classList.add('env-locked');
        } else {
            field.disabled = false;
            field.classList.remove('env-locked');
        }
    }
}

// ===== 传输抖动（网关自身失败）观测 =====
const RELAY_TAG_LABELS = {
    'proxy-connect': '代理连接失败',
    'proxy-timeout': '代理超时',
    'upstream-timeout': '上游超时',
    'client-canceled': '客户端取消',
    'transport-error': '其它传输错误',
};

function formatRelayTime(epochSeconds) {
    const value = Number(epochSeconds || 0);
    if (!value) return '-';
    const d = new Date(value * 1000);
    const pad = n => String(n).padStart(2, '0');
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function renderRelayFailures(payload) {
    const rows = document.getElementById('relayFailureRows');
    const summary = document.getElementById('relayFailureSummary');
    if (!rows || !summary) return;
    const data = payload || {};
    const items = Array.isArray(data.items) ? data.items : [];
    const buckets = Array.isArray(data.buckets) ? data.buckets : [];
    const holdSeconds = Number(data.hold_seconds ?? 0);
    const total = Number(data.total_in_window || 0);

    if (!items.length) {
        summary.textContent = `近 24 小时无传输抖动记录${holdSeconds ? `（当前冷却 ${holdSeconds}s）` : '（当前不冷却）'}`;
        rows.innerHTML = '<tr><td colspan="4" class="relay-failure-empty">暂无记录</td></tr>';
        return;
    }

    const bucketText = buckets
        .map(b => `${b.tag}×${b.count}`)
        .join('、');
    summary.textContent = `近 24 小时 ${total} 次${bucketText ? `：${bucketText}` : ''}${holdSeconds ? `（冷却 ${holdSeconds}s）` : '（不冷却）'}`;

    rows.innerHTML = items.map(item => {
        const tag = String(item.tag || 'unknown');
        const label = RELAY_TAG_LABELS[tag] || tag;
        const isProxy = tag.indexOf('proxy-') === 0;
        const reason = escapeHtml(String(item.reason || '').slice(0, 200));
        return `<tr>
            <td>${formatRelayTime(item.created_at)}</td>
            <td>${escapeHtml(String(item.credential_name || '').replace(/\.json$/, ''))}</td>
            <td><span class="relay-failure-tag${isProxy ? ' is-proxy' : ''}" title="${escapeHtml(label)}">${escapeHtml(tag)}</span></td>
            <td>${reason || '<span class="relay-failure-empty">—</span>'}</td>
        </tr>`;
    }).join('');
}

async function loadRelayFailures() {
    const summary = document.getElementById('relayFailureSummary');
    if (summary) summary.textContent = '正在刷新...';
    try {
        const res = await fetch('./config/relay-failures?limit=20&window_seconds=86400', {
            headers: getAuthHeaders(),
            cache: 'no-store',
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        renderRelayFailures(await res.json());
    } catch (err) {
        if (summary) summary.textContent = `刷新失败：${err.message}`;
    }
}

function applyAccountUsageDefaults() {
    for (const [key, id] of Object.entries(accountUsageFields)) {
        setConfigField(id, AppState.accountUsageDefaults[key]);
    }
    showStatus('已填入账号用量推荐值，点击「保存更改」应用', 'success');
}

async function saveConfig() {
    if (document.querySelector('[onclick="saveConfig()"]')?.disabled) return;
    try {
        const getValue = (id, def = '') => document.getElementById(id)?.value.trim() || def;
        const getInt = (id, def = 0) => parseInt(document.getElementById(id)?.value) || def;
        const getFloat = (id, def = 0.0) => parseFloat(document.getElementById(id)?.value) || def;
        const getChecked = (id, def = false) => document.getElementById(id)?.checked || def;

        const ttftField = document.getElementById('antigravityTtftFallbackSeconds');
        const ttftSeconds = ttftField.valueAsNumber;
        if (!Number.isInteger(ttftSeconds) || ttftSeconds < 0 || ttftSeconds > 86400) {
            ttftField.focus();
            showStatus('模型首次有效响应降级阈值须填写 0–86400 的整数秒', 'error');
            return;
        }
        const accountUsage = { enabled: getChecked('antigravityAccountUsageEnabled') };
        for (const [key, id] of Object.entries(accountUsageFields)) {
            const field = document.getElementById(id);
            const value = field.valueAsNumber;
            if (!Number.isSafeInteger(value) || value < 0) {
                window.revealCompatibilityField?.(field);
                window.setConfigSaveFeedback?.('error', '参数有误，请检查展开的设置');
                field.focus();
                showStatus('账号用量上限须填写非负整数，填 0 表示不限', 'error');
                return;
            }
            accountUsage[key] = value;
        }

        const pacingIntervals = {};
        for (const [key, id] of Object.entries(pacingIntervalFields)) {
            const field = document.getElementById(id);
            const value = field.valueAsNumber;
            if (!Number.isFinite(value) || value < 0 || value > 600) {
                window.revealCompatibilityField?.(field);
                window.setConfigSaveFeedback?.('error', '参数有误，请检查展开的设置');
                field.focus();
                showStatus('动态发起间隔须填写 0–600 之间的秒数', 'error');
                return;
            }
            pacingIntervals[key] = value;
        }
        if (pacingIntervals.antigravity_pacing_max_interval_seconds > 0
                && pacingIntervals.antigravity_pacing_max_interval_seconds < pacingIntervals.antigravity_pacing_min_interval_seconds) {
            window.revealCompatibilityField?.(document.getElementById('antigravityPacingMaxIntervalSeconds'));
            window.setConfigSaveFeedback?.('error', '动态间隔上限须不小于下限');
            document.getElementById('antigravityPacingMaxIntervalSeconds').focus();
            showStatus('动态发起间隔上限必须不小于下限，填 0 关闭动态间隔', 'error');
            return;
        }

        const config = {
            host: getValue('host', '0.0.0.0'),
            port: getInt('port', 7861),
            api_password: getValue('configApiPassword'),
            panel_password: getValue('configPanelPassword'),
            password: getValue('configPassword'),
            code_assist_endpoint: getValue('codeAssistEndpoint'),
            credentials_dir: getValue('credentialsDir'),
            // 全局代理入口已关闭；保存时清除旧的全局代理，账号代理策略独立保留。
            proxy: '',
            oauth_proxy_url: getValue('oauthProxyUrl'),
            googleapis_proxy_url: getValue('googleapisProxyUrl'),
            resource_manager_api_url: getValue('resourceManagerApiUrl'),
            service_usage_api_url: getValue('serviceUsageApiUrl'),
            antigravity_api_url: getValue('antigravityApiUrl'),
            remote_image_inline_mode: getValue('remoteImageInlineMode') || 'all',
            remote_image_inline_ips: getValue('remoteImageInlineIps')
                .split(/[\n,]/).map(line => line.trim()).filter(line => line && !line.startsWith('#')),
            remote_image_inline_trust_forwarded:
                document.getElementById('remoteImageInlineTrustForwarded')?.checked ?? false,
            auto_ban_enabled: getChecked('autoBanEnabled'),
            auto_ban_error_codes: getValue('autoBanErrorCodes').split(',')
                .map(c => parseInt(c.trim())).filter(c => !isNaN(c)),
            calls_per_rotation: getInt('callsPerRotation', 10),
            text_account_retry_status_codes: getValue('textAccountRetryStatusCodes'),
            retry_429_enabled: getChecked('retry429Enabled'),
            retry_429_max_retries: Number(getValue('retry429MaxRetries', '5')),
            retry_429_interval: getFloat('retry429Interval', 0.1),
            antigravity_relay_hold_seconds: getInt('antigravityRelayHoldSeconds', 60),
            compatibility_mode_enabled: getChecked('compatibilityModeEnabled'),
            return_thoughts_to_frontend: getChecked('returnThoughtsToFrontend'),
            model_thinking_policy: getValue('modelThinkingPolicy') || 'auto',
            antigravity_switch_credential_enabled: getChecked('antigravitySwitchCredentialEnabled'),
            antigravity_403_recheck_enabled: getChecked('antigravity403RecheckEnabled'),
            antigravity_403_recheck_interval: getInt('antigravity403RecheckInterval', 3600),
            antigravity_model_fallback_chain: getValue('antigravityModelFallbackChain'),
            antigravity_ttft_fallback_seconds: ttftSeconds,
            antigravity_hub_version: getValue('antigravityHubVersion'),
            antigravity_hub_cl: getValue('antigravityHubCl'),
            antigravity_pacing_enabled: getChecked('antigravityPacingEnabled'),
            antigravity_pacing_base_ms: getInt('antigravityPacingBaseMs', 80),
            ...pacingIntervals,
            antigravity_pacing_jitter_pct: getInt('antigravityPacingJitterPct', 50),
            antigravity_pacing_concurrency: getInt('antigravityPacingConcurrency', 15),
            antigravity_pacing_slot_wait_seconds: getValue('antigravityPacingSlotWaitSeconds', '30'),
            antigravity_fleet_enabled: getChecked('antigravityFleetEnabled'),
            antigravity_fleet_inflight: getInt('antigravityFleetInflight', 0),
            antigravity_fleet_rpm: getInt('antigravityFleetRpm', 0),
            antigravity_fleet_wait_seconds: getValue('antigravityFleetWaitSeconds', '60'),
            antigravity_dormant_enabled: getChecked('antigravityDormantEnabled'),
            antigravity_dormant_hours: getInt('antigravityDormantHours', 6),
            antigravity_account_usage: accountUsage,
            antigravity_quota_guard_enabled: getChecked('antigravityQuotaGuardEnabled'),
            antigravity_quota_guard_threshold: getFloat('antigravityQuotaGuardThreshold', 0.05),
            anti_truncation_max_attempts: getInt('antiTruncationMaxAttempts', 3),
            sensitive_word_replace_enabled: getChecked('sensitiveWordReplaceEnabled'),
            sensitive_word_replace_rules: getValue('sensitiveWordReplaceRules'),
            system_prompt_append: document.getElementById('systemPromptAppend')?.value ?? '',
            antigravity_system_prompt_enabled: document.getElementById('antigravitySystemPromptEnabled').checked,
            antigravity_system_as_user_enabled: document.getElementById('antigravitySystemAsUserEnabled').checked,
            antigravity_official_tool_alignment_enabled: document.getElementById('antigravityOfficialToolAlignmentEnabled').checked,
            antigravity_system_obfuscation_mode: document.getElementById('antigravitySystemObfuscationMode').value,
            prompt_fusion_enabled: document.getElementById('promptFusionEnabled').checked,
            sensitive_word_filter_mode: getValue('sensitiveWordFilterMode'),
            sensitive_word_use_default_keywords: getChecked('sensitiveWordUseDefaultKeywords'),
            keepalive_url: getValue('keepaliveUrl'),
            keepalive_interval: getInt('keepaliveInterval', 60),
            dingtalk_webhook_url: getValue('dingtalkWebhookUrl'),
            dingtalk_alert_status_codes: getValue('dingtalkAlertStatusCodes'),
            dingtalk_alert_window_minutes: getValue('dingtalkAlertWindowMinutes', '5'),
            dingtalk_alert_threshold: getValue('dingtalkAlertThreshold', '3'),
            dingtalk_alert_cooldown_minutes: getValue('dingtalkAlertCooldownMinutes', '30'),
            dingtalk_alert_template: getValue('dingtalkAlertTemplate'),
            dingtalk_all_accounts_alert_enabled: document.getElementById('dingtalkAllAccountsAlertEnabled')?.checked ?? true,
            dingtalk_alert_enabled: getChecked('dingtalkAlertEnabled'),
            dingtalk_all_accounts_alert_cooldown_minutes: getValue('dingtalkAllAccountsAlertCooldownMinutes', '60'),
            dingtalk_all_accounts_alert_template: getValue('dingtalkAllAccountsAlertTemplate'),
            call_records_retention_days: getInt('callRecordsRetentionDays', 30)
        };

        for (const [key, field] of Object.entries(AppState.captureSchema || {})) {
            const input = document.getElementById(`capture-${key}`);
            if (input && !input.disabled) {
                config[key] = field.type === 'boolean' ? input.checked : input.value;
            }
        }

        // 未填写的默认空值不能在保存其它配置时意外遮蔽日后的 Compose 环境变量。
        if (!config.dingtalk_webhook_url && !AppState.currentConfig.dingtalk_webhook_url) {
            delete config.dingtalk_webhook_url;
        }

        window.setConfigSaveFeedback?.('saving', '正在保存配置…');
        const response = await fetch('./config/save', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({ config })
        });

        const data = await response.json();

        if (response.ok) {
            let message = '配置保存成功';

            if (data.hot_updated && data.hot_updated.length > 0) {
                message += `，以下配置已立即生效: ${data.hot_updated.join(', ')}`;
            }

            if (data.restart_required && data.restart_required.length > 0) {
                message += `\n⚠️ 重启提醒: ${data.restart_notice}`;
                showStatus(message, 'info');
            } else {
                showStatus(message, 'success');
            }

            await loadConfig();
            window.setConfigSaveFeedback?.('success', data.restart_required?.length ? '✓ 保存成功，部分配置需重启生效' : '✓ 配置保存成功');
            window.refreshCompatibilitySummary?.();
        } else {
            window.setConfigSaveFeedback?.('error', '保存失败，请检查错误提示后重试');
            showStatus(`保存配置失败: ${data.detail || data.error || '未知错误'}`, 'error');
        }
    } catch (error) {
        window.setConfigSaveFeedback?.('error', '网络错误，未确认保存成功，请重试');
        showStatus(`网络错误: ${error.message}`, 'error');
    }
}

// 镜像网址配置
async function resetWebhookToEnvironment() {
    try {
        const response = await fetch('./config/save', {
            method: 'POST', headers: getAuthHeaders(),
            body: JSON.stringify({ config: { dingtalk_webhook_url: null } })
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '恢复环境配置失败');
        await loadConfig();
        showStatus('已取消数据库 Webhook 覆盖，使用 Compose / 环境变量', 'success');
    } catch (error) { showStatus(error.message, 'error'); }
}

const mirrorUrls = {
    codeAssistEndpoint: 'https://gcli-api.sukaka.top/cloudcode-pa',
    oauthProxyUrl: 'https://gcli-api.sukaka.top/oauth2',
    googleapisProxyUrl: 'https://gcli-api.sukaka.top/googleapis',
    resourceManagerApiUrl: 'https://gcli-api.sukaka.top/cloudresourcemanager',
    serviceUsageApiUrl: 'https://gcli-api.sukaka.top/serviceusage',
    antigravityApiUrl: 'https://gcli-api.sukaka.top/daily-cloudcode-pa'
};

const officialUrls = {
    codeAssistEndpoint: 'https://cloudcode-pa.googleapis.com',
    oauthProxyUrl: 'https://oauth2.googleapis.com',
    googleapisProxyUrl: 'https://www.googleapis.com',
    resourceManagerApiUrl: 'https://cloudresourcemanager.googleapis.com',
    serviceUsageApiUrl: 'https://serviceusage.googleapis.com',
    antigravityApiUrl: 'https://daily-cloudcode-pa.googleapis.com'
};

function useMirrorUrls() {
    if (confirm('确定要将所有端点配置为镜像网址吗？')) {
        for (const [fieldId, url] of Object.entries(mirrorUrls)) {
            const field = document.getElementById(fieldId);
            if (field && !field.disabled) field.value = url;
        }
        showStatus('✅ 已切换到镜像网址配置，记得点击"保存配置"按钮保存设置', 'success');
    }
}

function restoreOfficialUrls() {
    if (confirm('确定要将所有端点配置为官方地址吗？')) {
        for (const [fieldId, url] of Object.entries(officialUrls)) {
            const field = document.getElementById(fieldId);
            if (field && !field.disabled) field.value = url;
        }
        showStatus('✅ 已切换到官方端点配置，记得点击"保存配置"按钮保存设置', 'success');
    }
}

// =====================================================================
// Token 计费看板
// =====================================================================
let billingCurrency = 'CNY';

function billingRangeAfterApiKeySelection(currentRange, apiKeyId) {
    if (apiKeyId) return 'quota';
    return currentRange === 'quota' ? 'today' : currentRange;
}

function syncBillingQuotaPeriodControl() {
    const apiKeyId = document.getElementById('billingApiKeyFilter')?.value || '';
    const button = document.getElementById('billingQuotaRangeButton');
    const option = document.querySelector('#billingRange option[value="quota"]');
    if (button) {
        button.hidden = !apiKeyId;
        button.disabled = !apiKeyId;
    }
    if (option) {
        option.hidden = !apiKeyId;
        option.disabled = !apiKeyId;
    }
}

function handleBillingApiKeyChange() {
    const apiKeyId = document.getElementById('billingApiKeyFilter')?.value || '';
    const rangeSelect = document.getElementById('billingRange');
    if (rangeSelect) {
        rangeSelect.value = billingRangeAfterApiKeySelection(rangeSelect.value, apiKeyId);
    }
    syncBillingQuotaPeriodControl();
    loadBillingDashboard({ includePricing: false });
}

function setBillingRange(range) {
    const apiKeyId = document.getElementById('billingApiKeyFilter')?.value || '';
    if (range === 'quota' && !apiKeyId) {
        showStatus('请先选择一个密钥，再查看额度周期', 'error');
        return;
    }
    const select = document.getElementById('billingRange');
    if (select) select.value = range;
    document.querySelectorAll('.billing-range-button').forEach(button => {
        const active = button.dataset.range === range;
        button.classList.toggle('active', active);
        button.setAttribute('aria-selected', String(active));
    });
    loadBillingDashboard({ includePricing: false });
}

function stopBillingAutoRefresh() {
    if (AppState.billingRefreshInterval) {
        clearInterval(AppState.billingRefreshInterval);
        AppState.billingRefreshInterval = null;
    }
}

function startBillingAutoRefresh() {
    stopBillingAutoRefresh();
    AppState.billingRefreshInterval = setInterval(() => {
        const billingTab = document.getElementById('billingTab');
        if (document.visibilityState !== 'visible' || !billingTab?.classList.contains('active')) return;
        if (document.getElementById('billingRange')?.value === 'quota') return;
        loadBillingDashboard({ includePricing: false, silent: true });
    }, 10000);
}

function formatBillingNumber(value) {
    const tokens = Number(value);
    const millions = (Number.isFinite(tokens) ? Math.max(tokens, 0) : 0) / 1_000_000;
    return `${millions.toFixed(3)}M`;
}

function formatBillingCount(value) {
    return new Intl.NumberFormat('zh-CN').format(Number(value) || 0);
}

function formatBillingCost(value, currency = billingCurrency) {
    const amount = Number(value);
    const rounded = Number.isFinite(amount) ? Math.round((amount + Number.EPSILON) * 100) / 100 : 0;
    return `${rounded.toFixed(2)} ${currency}`;
}

function billingEmpty(message = '暂无账单数据') {
    return `<div class="billing-empty">${escapeHtml(message)}</div>`;
}

function renderBillingTrend(items, currency) {
    if (!items.length) return billingEmpty('所选范围暂无每日账单');
    const number = value => Number.isFinite(Number(value)) ? Math.max(0, Number(value)) : 0;
    const days = [...items].sort((a, b) => String(a.billing_date).localeCompare(String(b.billing_date)));
    const values = days.map(day => number(day.total_tokens));
    const total = values.reduce((sum, value) => sum + value, 0);
    const peak = Math.max(...values);
    const ceiling = peak || 1;
    const x = index => days.length === 1 ? 300 : 62 + index * 500 / (days.length - 1);
    const y = value => 180 - value / ceiling * 140;
    const points = values.map((value, index) => `${x(index)},${y(value)}`).join(' ');
    const grid = [0, .5, 1].map(part => `<line x1="62" x2="562" y1="${y(ceiling * part)}" y2="${y(ceiling * part)}" class="daily-grid"/><text x="52" y="${y(ceiling * part) + 4}" text-anchor="end">${formatBillingNumber(peak * part)}</text>`).join('');
    const labels = days.map((day, index) => index === 0 || index === days.length - 1 || (days.length > 4 && index === Math.floor(days.length / 2))
        ? `<text x="${x(index)}" y="207" text-anchor="middle">${escapeHtml(String(day.billing_date).slice(-5))}</text>` : '').join('');
    const dots = days.map((day, index) => `<circle cx="${x(index)}" cy="${y(values[index])}" r="4" tabindex="0" role="img" aria-label="${escapeHtml(day.billing_date)}，${formatBillingNumber(values[index])} Tokens，${escapeHtml(formatBillingCost(day.total_cost, currency))}"><title>${escapeHtml(day.billing_date)} · ${formatBillingNumber(values[index])} Tokens · ${escapeHtml(formatBillingCost(day.total_cost, currency))}</title></circle>`).join('');
    return `<div class="daily-trend">
        <div class="daily-summary"><div><span>累计用量</span><strong>${formatBillingNumber(total)} <small>Tokens</small></strong></div><div><span>单日峰值</span><strong>${formatBillingNumber(peak)}</strong></div><div><span>累计费用</span><strong>${escapeHtml(formatBillingCost(days.reduce((sum, day) => sum + number(day.total_cost), 0), currency))}</strong></div></div>
        <div class="daily-chart-label"><span>每日 Token 用量</span><span>${days.length} 个账单日</span></div>
        <svg class="daily-chart" viewBox="0 0 600 220" role="group" aria-label="每日 Token 用量走势，详细数据见下方每日明细">${grid}<polygon points="${x(0)},180 ${points} ${x(days.length - 1)},180" class="daily-area"/><polyline points="${points}" class="daily-line"/>${dots}${labels}</svg>
        <details class="daily-details"><summary>每日明细 · ${days.length} 天</summary><div class="daily-table-wrap"><table><thead><tr><th>日期</th><th>Tokens</th><th>费用</th></tr></thead><tbody>${days.map((day,index) => `<tr><td>${escapeHtml(day.billing_date)}</td><td>${formatBillingNumber(values[index])}</td><td>${escapeHtml(formatBillingCost(day.total_cost,currency))}</td></tr>`).join('')}</tbody></table></div></details>
    </div>`;
}

function renderBillingRanking(items, nameKey, currency) {
    if (!items.length) return billingEmpty();
    const maxTokens = Math.max(...items.map(item => Number(item.total_tokens) || 0), 1);
    return items.map((item, index) => {
        const tokens = Number(item.total_tokens) || 0;
        const width = Math.max(3, Math.round(tokens / maxTokens * 100));
        const name = nameKey === 'credential_name' ? (item.user_email?.trim() || item.credential_name) : item[nameKey];
        return `<div class="billing-ranking-row">
            <div class="billing-ranking-meta"><strong>${index + 1}. ${escapeHtml(name)}</strong><span>${formatBillingNumber(tokens)} tokens · ${escapeHtml(formatBillingCost(item.total_cost, currency))}</span></div>
            <div class="billing-bar" role="img" aria-label="${escapeHtml(name)} ${formatBillingNumber(tokens)} tokens"><span style="width:${width}%"></span></div>
        </div>`;
    }).join('');
}

function buildBillingQuotaPeriodDashboard(item) {
    const totalTokens = Math.max(Number(item?.quota_tokens_used) || 0, 0);
    const totalCost = item?.quota_used ?? '0.00000000';
    const currency = item?.currency || billingCurrency;
    return {
        source: 'api-key-quota',
        summary: {
            range: 'quota',
            total_tokens: totalTokens,
            total_cost: totalCost,
            input_tokens: 0,
            output_tokens: 0,
            cache_tokens: 0,
            thought_tokens: 0,
            input_cost: '0.00000000',
            output_cost: '0.00000000',
            cache_cost: '0.00000000',
            success_count: 0,
            failed_count: 0,
            unknown_usage_count: 0,
            daily_trend: [],
        },
        accounts: { items: [] },
        models: { items: [] },
        keys: {
            items: [{
                api_key_id: item?.id || '',
                currency,
                total_tokens: totalTokens,
                total_cost: totalCost,
            }],
        },
        quota_item: item || {},
    };
}

async function loadBillingDashboard({ includePricing = true, silent = false } = {}) {
    if (AppState.billingRefreshInFlight) { AppState.billingRefreshPending = true; return; }
    AppState.billingRefreshInFlight = true;
    const rangeSelect = document.getElementById('billingRange');
    const apiKeyId = document.getElementById('billingApiKeyFilter')?.value || '';
    let range = rangeSelect?.value || 'today';
    if (range === 'quota' && !apiKeyId) {
        range = 'today';
        if (rangeSelect) rangeSelect.value = range;
    }
    const quotaPeriodView = range === 'quota';
    const billingDesktop = Boolean(document.querySelector('.billing-shell'));
    syncBillingQuotaPeriodControl();
    document.querySelectorAll('.billing-range-button').forEach(button => {
        const active = button.dataset.range === range;
        button.classList.toggle('active', active);
        button.setAttribute('aria-selected', String(active));
    });
    const rangeLabels = { quota: '当前额度周期', today: '当天', '7d': '近 7 天', '14d': '近 14 天', '30d': '近 30 天' };
    const rangeLabel = rangeLabels[range] || range;
    const rangeLabelElement = document.getElementById('billingRangeLabel');
    if (rangeLabelElement) rangeLabelElement.textContent = rangeLabel;
    const trendNote = document.getElementById('billingTrendNote');
    if (trendNote) trendNote.textContent = quotaPeriodView ? '与密钥管理一致' : (range === 'today' ? '今天' : `${rangeLabel}趋势`);
    try {
        const dashboardQuery = new URLSearchParams({ range, page_size: '10' });
        if (apiKeyId) dashboardQuery.set('api_key_id', apiKeyId);
        const requests = [
            fetch(
                quotaPeriodView
                    ? `./api-keys/${encodeURIComponent(apiKeyId)}`
                    : `./billing/dashboard?${dashboardQuery.toString()}`,
                { headers: getAuthHeaders() }
            )
        ];
        if (includePricing) requests.push(fetch('./billing/pricing', { headers: getAuthHeaders() }));
        else requests.push(Promise.resolve(null));
        if (includePricing || !AppState.apiKeyItems.length) {
            requests.push(fetch('./api-keys?page_size=100', { headers: getAuthHeaders() }));
        } else {
            requests.push(Promise.resolve(null));
        }
        const [dashboardResponse, pricingResponse, apiKeysResponse] = await Promise.all(requests);
        const primaryData = await dashboardResponse.json();
        if (!dashboardResponse.ok) throw new Error(primaryData.detail || (quotaPeriodView ? '加载密钥额度失败' : '加载计费看板失败'));
        const dashboard = quotaPeriodView ? buildBillingQuotaPeriodDashboard(primaryData) : primaryData;
        const pricing = pricingResponse ? await pricingResponse.json() : null;
        if (pricingResponse && !pricingResponse.ok) throw new Error(pricing.detail || '加载价格配置失败');
        const apiKeys = apiKeysResponse ? await apiKeysResponse.json() : null;
        if (apiKeysResponse && !apiKeysResponse.ok) throw new Error(apiKeys.detail || '加载密钥列表失败');
        if (apiKeys) {
            AppState.apiKeyItems = apiKeys.items || [];
            updateBillingKeyFilter();
        }
        if (quotaPeriodView) {
            const existingIndex = AppState.apiKeyItems.findIndex(item => item.id === primaryData.id);
            if (existingIndex >= 0) AppState.apiKeyItems[existingIndex] = primaryData;
            else AppState.apiKeyItems.push(primaryData);
        }
        if (range !== (document.getElementById('billingRange')?.value || 'today')
                || apiKeyId !== (document.getElementById('billingApiKeyFilter')?.value || '')) return;
        const summary = dashboard.summary || {};
        const accounts = dashboard.accounts || { items: [] };
        const models = dashboard.models || { items: [] };
        const keys = dashboard.keys || { items: [] };
        if (pricing) billingCurrency = pricing.currency || billingCurrency;
        if (quotaPeriodView && dashboard.quota_item?.currency) billingCurrency = dashboard.quota_item.currency;
        document.getElementById('billingTotalTokens').textContent = formatBillingNumber(summary.total_tokens);
        document.getElementById('billingTotalCost').textContent = billingDesktop ? `总费用 ${formatBillingCost(summary.total_cost, billingCurrency)}` : formatBillingCost(summary.total_cost, billingCurrency);
        const breakdownLabel = document.getElementById('billingTokenBreakdownLabel');
        const costLabel = document.getElementById('billingCostBreakdownLabel');
        const requestLabel = document.getElementById('billingRequestCountsLabel');
        const quotaItem = dashboard.quota_item || {};
        if (breakdownLabel) breakdownLabel.textContent = quotaPeriodView ? '剩余额度' : '输入 / 输出 / 缓存 / 思考';
        if (costLabel) costLabel.textContent = quotaPeriodView ? '已花费' : (billingDesktop ? '总费用' : '输入 / 输出 / 缓存费用');
        if (requestLabel) requestLabel.textContent = quotaPeriodView ? '重置策略 / 周期开始' : (billingDesktop ? '成功 / 失败 / 未知用量' : '成功 / 失败 / 未知');
        document.getElementById('billingTokenBreakdown').textContent = quotaPeriodView
            ? formatApiKeyAmount(quotaItem.quota_remaining, quotaItem.currency)
            : `${formatBillingNumber(summary.input_tokens)} / ${formatBillingNumber(summary.output_tokens)} / ${formatBillingNumber(summary.cache_tokens)} / ${formatBillingNumber(summary.thought_tokens)}`;
        const costBreakdown = document.getElementById('billingCostBreakdown');
        if (costBreakdown) {
            costBreakdown.textContent = quotaPeriodView
                ? formatBillingCost(summary.total_cost, billingCurrency)
                : (billingDesktop
                    ? formatBillingCost(summary.total_cost, billingCurrency)
                    : `${formatBillingCost(summary.input_cost, billingCurrency)} / ${formatBillingCost(summary.output_cost, billingCurrency)} / ${formatBillingCost(summary.cache_cost, billingCurrency)}`);
        }
        const resetText = quotaItem.reset_mode === 'monthly' ? '每月自动重置' : (quotaItem.kind === 'managed' ? '手动重置' : '不限额');
        document.getElementById('billingRequestCounts').textContent = quotaPeriodView
            ? `${resetText} / ${quotaItem.quota_period_start || '—'}`
            : `${formatBillingCount(summary.success_count)} / ${formatBillingCount(summary.failed_count)} / ${formatBillingCount(summary.unknown_usage_count)}`;
        const quotaDetailMessage = '额度周期总额已与密钥管理同步；分类明细请切换到当天、7天、14天或30天。';
        if (billingDesktop) {
            document.getElementById('billingTrend').innerHTML = quotaPeriodView ? billingEmpty(quotaDetailMessage) : renderBillingTrend(summary.daily_trend || [], billingCurrency);
            document.getElementById('billingAccounts').innerHTML = quotaPeriodView ? billingEmpty(quotaDetailMessage) : renderBillingRanking(accounts.items || [], 'credential_name', billingCurrency);
            document.getElementById('billingModels').innerHTML = quotaPeriodView ? billingEmpty(quotaDetailMessage) : renderBillingRanking(models.items || [], 'model', billingCurrency);
            document.getElementById('billingKeys').innerHTML = renderBillingRanking(
                (keys.items || []).map(item => ({ ...item, api_key_name: apiKeyName(item.api_key_id) })),
                'api_key_name', billingCurrency
            );
        } else {
            document.getElementById('billingTrend').innerHTML = quotaPeriodView ? quotaDetailMessage : ((summary.daily_trend || []).map(item => `<div>${escapeHtml(item.billing_date)}: ${formatBillingNumber(item.total_tokens)} tokens · ${escapeHtml(formatBillingCost(item.total_cost, billingCurrency))}</div>`).join('') || '暂无数据');
            document.getElementById('billingAccounts').innerHTML = quotaPeriodView ? quotaDetailMessage : ((accounts.items || []).map(item => `<div>${escapeHtml(item.user_email?.trim() || item.credential_name)}: ${formatBillingNumber(item.total_tokens)} tokens · ${escapeHtml(formatBillingCost(item.total_cost, item.currency))}</div>`).join('') || '暂无数据');
            document.getElementById('billingModels').innerHTML = quotaPeriodView ? quotaDetailMessage : ((models.items || []).map(item => `<div>${escapeHtml(item.model)}: ${formatBillingNumber(item.total_tokens)} tokens · ${escapeHtml(formatBillingCost(item.total_cost, item.currency))}</div>`).join('') || '暂无数据');
            document.getElementById('billingKeys').innerHTML = (keys.items || []).map(item => `<div>${escapeHtml(apiKeyName(item.api_key_id))}: ${formatBillingNumber(item.total_tokens)} tokens · ${escapeHtml(formatBillingCost(item.total_cost, item.currency))}</div>`).join('') || '暂无数据';
        }
        const modelPriceList = pricing ? document.getElementById('billingModelPrices') : null;
        if (pricing) {
            const defaultPrice = pricing.default || {};
            for (const [id, key] of [['billingDefaultInput', 'input_price'], ['billingDefaultOutput', 'output_price'], ['billingDefaultCache', 'cache_price']]) {
                const input = document.getElementById(id);
                if (input && document.activeElement !== input) input.value = defaultPrice[key] || '';
            }
        }
        if (modelPriceList && pricing) {
            modelPriceList.innerHTML = (pricing.models || []).map(item => billingDesktop
                ? `<div class="billing-model-price-row"><span><strong>${escapeHtml(item.model)}</strong> · 输入 ${escapeHtml(item.input_price)} / 输出 ${escapeHtml(item.output_price)} / 缓存 ${escapeHtml(item.cache_price)} ${escapeHtml(item.currency)}</span><button type="button" class="billing-model-price-delete" data-model="${escapeHtml(item.model)}">删除</button></div>`
                : `<div>${escapeHtml(item.model)}: 输入 ${escapeHtml(item.input_price)} / 输出 ${escapeHtml(item.output_price)} / 缓存 ${escapeHtml(item.cache_price)} ${escapeHtml(item.currency)} <button type="button" class="billing-model-price-delete" data-model="${escapeHtml(item.model)}">删除</button></div>`
            ).join('') || (billingDesktop ? billingEmpty('暂无模型专属价格') : '暂无模型专属价格');
            modelPriceList.querySelectorAll('.billing-model-price-delete').forEach(button => {
                button.addEventListener('click', () => deleteBillingModelPrice(button.dataset.model));
            });
        }
    } catch (error) {
        if (!silent) showStatus(`计费看板加载失败: ${error.message}`, 'error');
    } finally {
        AppState.billingRefreshInFlight = false;
        if (AppState.billingRefreshPending) {
            AppState.billingRefreshPending = false;
            loadBillingDashboard();
        }
    }
}

async function saveBillingDefaultPrice() {
    const payload = {
        input_price: document.getElementById('billingDefaultInput').value || 0,
        output_price: document.getElementById('billingDefaultOutput').value || 0,
        cache_price: document.getElementById('billingDefaultCache').value || 0,
        currency: billingCurrency
    };
    try {
        const response = await fetch('./billing/pricing/default', { method: 'PUT', headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '保存价格失败');
        showStatus(data.recalculating ? '默认价格已保存，历史费用正在后台重算' : '默认价格已保存', 'success');
        await loadBillingDashboard();
    } catch (error) {
        showStatus(`保存价格失败: ${error.message}`, 'error');
    }
}

async function saveBillingModelPrice() {
    const model = document.getElementById('billingModelName')?.value.trim();
    if (!model || model === 'default') {
        showStatus('请输入有效的模型名', 'error');
        return;
    }
    const payload = {
        input_price: document.getElementById('billingModelInput').value || 0,
        output_price: document.getElementById('billingModelOutput').value || 0,
        cache_price: document.getElementById('billingModelCache').value || 0,
        currency: billingCurrency
    };
    try {
        const response = await fetch(`./billing/pricing/models/${encodeURIComponent(model)}`, { method: 'PUT', headers: { ...getAuthHeaders(), 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '保存模型价格失败');
        showStatus(data.recalculating ? `模型价格已保存：${model}，历史费用正在后台重算` : `模型价格已保存：${model}`, 'success');
        await loadBillingDashboard();
    } catch (error) {
        showStatus(`保存模型价格失败: ${error.message}`, 'error');
    }
}

async function deleteBillingModelPrice(model) {
    if (!model || !confirm(`确定删除 ${model} 的专属价格吗？`)) return;
    try {
        const response = await fetch(`./billing/pricing/models/${encodeURIComponent(model)}`, { method: 'DELETE', headers: getAuthHeaders() });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '删除模型价格失败');
        showStatus(data.recalculating ? `模型价格已删除：${model}，历史费用正在后台按默认价格重算` : `模型价格已删除：${model}`, 'success');
        await loadBillingDashboard();
    } catch (error) {
        showStatus(`删除模型价格失败: ${error.message}`, 'error');
    }
}

// =====================================================================
// 使用统计
// =====================================================================
async function refreshUsageStats() {
    const loading = document.getElementById('usageLoading');
    const list = document.getElementById('usageList');

    try {
        loading.style.display = 'block';
        list.innerHTML = '';

        const [statsResponse, aggregatedResponse] = await Promise.all([
            fetch('./usage/stats', { headers: getAuthHeaders() }),
            fetch('./usage/aggregated', { headers: getAuthHeaders() })
        ]);

        if (statsResponse.status === 401 || aggregatedResponse.status === 401) {
            showStatus('认证失败，请重新登录', 'error');
            setTimeout(() => location.reload(), 1500);
            return;
        }

        const statsData = await statsResponse.json();
        const aggregatedData = await aggregatedResponse.json();

        if (statsResponse.ok && aggregatedResponse.ok) {
            AppState.usageStatsData = statsData.success ? statsData.data : statsData;

            const aggData = aggregatedData.success ? aggregatedData.data : aggregatedData;
            document.getElementById('totalApiCalls').textContent = aggData.total_calls_24h || 0;
            document.getElementById('totalFiles').textContent = aggData.total_files || 0;
            document.getElementById('avgCallsPerFile').textContent = (aggData.avg_calls_per_file || 0).toFixed(1);

            await loadAntigravityWarmupOverview(false);
            renderUsageList();

            showStatus(`已加载 ${aggData.total_files || Object.keys(AppState.usageStatsData).length} 个文件的使用统计`, 'success');
        } else {
            const errorMsg = statsData.detail || aggregatedData.detail || '加载使用统计失败';
            showStatus(`错误: ${errorMsg}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    } finally {
        loading.style.display = 'none';
    }
}

function renderUsageList() {
    const list = document.getElementById('usageList');
    list.innerHTML = '';

    if (Object.keys(AppState.usageStatsData).length === 0) {
        list.innerHTML = '<p style="text-align: center; color: #666;">暂无使用统计数据</p>';
        return;
    }

    for (const [filename, stats] of Object.entries(AppState.usageStatsData)) {
        const card = document.createElement('div');
        card.className = 'usage-card';

        const calls24h = stats.calls_24h || 0;

        card.innerHTML = `
            <div class="usage-header">
                <div class="usage-filename">${filename}</div>
                ${buildAntigravityWarmupBadge(AppState.antigravityWarmup.accounts[filename])}
            </div>
            <div class="usage-info">
                <div class="usage-info-item" style="grid-column: 1 / -1;">
                    <span class="usage-info-label">24小时内调用次数</span>
                    <span class="usage-info-value" style="font-size: 24px; font-weight: bold; color: #007bff;">${calls24h}</span>
                </div>
            </div>
            <div class="usage-actions">
                <button class="usage-btn reset" onclick="resetSingleUsageStats('${filename}')">重置统计</button>
            </div>
        `;

        list.appendChild(card);
    }
}

async function resetSingleUsageStats(filename) {
    if (!confirm(`确定要重置 ${filename} 的使用统计吗？`)) return;

    try {
        const response = await fetch('./usage/reset', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({ filename })
        });

        const data = await response.json();

        if (response.ok && data.success) {
            showStatus(data.message, 'success');
            await refreshUsageStats();
        } else {
            showStatus(`重置失败: ${data.message || data.detail || data.error || '未知错误'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    }
}

async function resetAllUsageStats() {
    if (!confirm('确定要重置所有文件的使用统计吗？此操作不可恢复！')) return;

    try {
        const response = await fetch('./usage/reset', {
            method: 'POST',
            headers: getAuthHeaders(),
            body: JSON.stringify({})
        });

        const data = await response.json();

        if (response.ok && data.success) {
            showStatus(data.message, 'success');
            await refreshUsageStats();
        } else {
            showStatus(`重置失败: ${data.message || data.detail || data.error || '未知错误'}`, 'error');
        }
    } catch (error) {
        showStatus(`网络错误: ${error.message}`, 'error');
    }
}

// =====================================================================
// 冷却倒计时自动更新
// =====================================================================
function startCooldownTimer() {
    if (AppState.cooldownTimerInterval) {
        clearInterval(AppState.cooldownTimerInterval);
    }

    AppState.cooldownTimerInterval = setInterval(() => {
        updateCooldownDisplays();
    }, 1000);
}

function stopCooldownTimer() {
    if (AppState.cooldownTimerInterval) {
        clearInterval(AppState.cooldownTimerInterval);
        AppState.cooldownTimerInterval = null;
    }
}

function updateCooldownDisplays() {
    const currentTime = Date.now() / 1000;
    const managers = [AppState.creds, AppState.antigravityCreds];

    // 到期后立刻从本地状态移除冷却；Antigravity 的临时 429 同步恢复为无错误。
    managers.forEach(manager => {
        const changedFilenames = [];
        for (const credInfo of Object.values(manager.data)) {
            const cooldowns = credInfo.model_cooldowns || {};
            const expiredModels = Object.entries(cooldowns)
                .filter(([, until]) => Number(until) <= currentTime)
                .map(([model]) => model);
            const holdExpired = credInfo.transient_hold_until > 0 && credInfo.transient_hold_until <= currentTime;
            if (expiredModels.length === 0 && !holdExpired) continue;
            if (holdExpired) credInfo.transient_hold_until = 0;

            expiredModels.forEach(model => delete cooldowns[model]);
            if (manager.type === 'antigravity' && Object.keys(cooldowns).length === 0) {
                credInfo.status.error_codes = (credInfo.status.error_codes || [])
                    .filter(code => Number(code) !== 429);
            }
            changedFilenames.push(credInfo.filename);
        }
        // 精准更新：只重建受影响卡片的状态徽章区，不做整表 renderList，
        // 避免冷却到期把用户展开的「查看额度/查看内容/查看报错」面板收回去。
        if (changedFilenames.length > 0) {
            const list = document.getElementById(manager.getElementId('CredsList'));
            if (!list) return;
            const changed = new Set(changedFilenames);
            list.querySelectorAll('.cred-card').forEach(card => {
                const filename = card.querySelector('.cred-filename')?.textContent;
                if (!filename || !changed.has(filename)) return;
                const credInfo = manager.data[filename];
                const statusDiv = card.querySelector('.cred-status');
                if (credInfo && statusDiv) {
                    statusDiv.innerHTML = buildCredStatusBadges(credInfo, manager);
                }
            });
        }
    });

    // 更新模型级冷却的显示
    document.querySelectorAll('.cooldown-badge').forEach(badge => {
        const manager = badge.getAttribute('data-manager') === 'antigravity'
            ? AppState.antigravityCreds
            : AppState.creds;
        const card = badge.closest('.cred-card');
        const filename = card?.querySelector('.cred-filename')?.textContent;
        const credInfo = filename ? manager.data[filename] : null;

        if (credInfo && credInfo.model_cooldowns) {
            const model = badge.getAttribute('data-model');
            if (model) {
                const cooldownUntil = credInfo.model_cooldowns[model];
                if (cooldownUntil) {
                    const remaining = Math.max(0, Math.floor(cooldownUntil - currentTime));
                    if (remaining > 0) {
                        const shortModel = model.replace('gemini-', '').replace('-exp', '')
                            .replace('2.0-', '2-').replace('1.5-', '1.5-');
                        const timeDisplay = formatCooldownTime(remaining).replace(/s$/, '').replace(/ /g, '');
                        badge.innerHTML = `⏰ ${shortModel}: ${timeDisplay}`;
                    }
                }
            }
        }
    });
}

// =====================================================================
// 版本信息管理
// =====================================================================

function updateVersionIndicator(data) {
    const link = document.getElementById('versionInfo');
    if (!link) return;
    const available = data.success === true && data.check_update !== false && data.has_update === true;
    link.classList.toggle('has-update', available);
    link.title = available ? `发现不同版本：v${data.latest_version || '最新'}，点击查看 Packages` : '查看仓库 Packages';
    link.setAttribute('aria-label', available ? '发现新版本，查看仓库 Packages（新窗口打开）' : '查看仓库 Packages（新窗口打开）');
}

// 首屏静默检查更新，同时展示当前版本。

async function fetchAndDisplayVersion() {
    try {
        const response = await fetch('./version/info');
        const data = await response.json();
        updateVersionIndicator(data);

        const versionText = document.getElementById('versionText');

        if (data.success) {
            // 只显示版本号
            versionText.textContent = `v${data.version}`;
            versionText.title = `完整版本: ${data.full_hash}\n提交信息: ${data.message}\n提交时间: ${data.date}`;
            versionText.style.cursor = 'pointer';
            fetch('./version/info?check_update=true').then(response => response.json())
                .then(updateVersionIndicator).catch(() => updateVersionIndicator({ success: false }));
        } else {
            versionText.textContent = '未知版本';
            versionText.title = data.error || '无法获取版本信息';
        }
    } catch (error) {
        updateVersionIndicator({ success: false });
        console.error('获取版本信息失败:', error);
        const versionText = document.getElementById('versionText');
        if (versionText) {
            versionText.textContent = '版本信息获取失败';
        }
    }
}

// 检查更新
async function checkForUpdates() {
    const checkBtn = document.getElementById('checkUpdateBtn');
    if (!checkBtn) return;

    const originalText = checkBtn.textContent;

    try {
        // 显示检查中状态
        checkBtn.textContent = '检查中...';
        checkBtn.disabled = true;

        // 调用API检查更新
        const response = await fetch('./version/info?check_update=true');
        const data = await response.json();
        updateVersionIndicator(data);

        if (data.success) {
            if (data.check_update === false) {
                // 检查更新失败
                showStatus(`检查更新失败: ${data.update_error || '未知错误'}`, 'error');
            } else if (data.has_update === true) {
                // 有更新
                const updateMsg = `发现新版本！\n当前: v${data.version}\n最新: v${data.latest_version}\n\n更新内容: ${data.latest_message || '无'}`;
                showStatus(updateMsg.replace(/\n/g, ' '), 'warning');

                // 更新按钮样式
                checkBtn.style.backgroundColor = '#ffc107';
                checkBtn.textContent = '有新版本';

                setTimeout(() => {
                    checkBtn.style.backgroundColor = '#17a2b8';
                    checkBtn.textContent = originalText;
                }, 5000);
            } else if (data.has_update === false) {
                // 已是最新
                showStatus('已是最新版本！', 'success');

                checkBtn.style.backgroundColor = '#28a745';
                checkBtn.textContent = '已是最新';

                setTimeout(() => {
                    checkBtn.style.backgroundColor = '#17a2b8';
                    checkBtn.textContent = originalText;
                }, 3000);
            } else {
                // 无法确定
                showStatus('无法确定是否有更新', 'info');
            }
        } else {
            showStatus(`检查更新失败: ${data.error}`, 'error');
        }
    } catch (error) {
        updateVersionIndicator({ success: false });
        console.error('检查更新失败:', error);
        showStatus(`检查更新失败: ${error.message}`, 'error');
    } finally {
        checkBtn.disabled = false;
        if (checkBtn.textContent === '检查中...') {
            checkBtn.textContent = originalText;
        }
    }
}

// =====================================================================
// 页面初始化
// =====================================================================
window.onload = async function () {
    const autoLoginSuccess = await autoLogin();

    if (!autoLoginSuccess) {
        showStatus('请输入密码登录', 'info');
    } else {
        // 登录成功后获取版本信息
        await fetchAndDisplayVersion();
    }

    startCooldownTimer();

    const antigravityAuthBtn = document.getElementById('getAntigravityAuthBtn');
    if (antigravityAuthBtn) {
        antigravityAuthBtn.addEventListener('click', startAntigravityAuth);
    }
};

// 拖拽功能 - 初始化
document.addEventListener('DOMContentLoaded', function () {
    const uploadArea = document.getElementById('uploadArea');

    if (uploadArea) {
        uploadArea.addEventListener('dragover', (event) => {
            event.preventDefault();
            uploadArea.classList.add('dragover');
        });

        uploadArea.addEventListener('dragleave', (event) => {
            event.preventDefault();
            uploadArea.classList.remove('dragover');
        });

        uploadArea.addEventListener('drop', (event) => {
            event.preventDefault();
            uploadArea.classList.remove('dragover');
            AppState.uploadFiles.addFiles(Array.from(event.dataTransfer.files));
        });
    }
});

function autoSetKeepaliveUrl() {
    const url = `${window.location.protocol}//${window.location.host}`;
    document.getElementById('keepaliveUrl').value = url;
}

async function fetchPX6Proxies(importNodes = false) {
    const keyInput = document.getElementById('proxyPX6ApiKey');
    const apiKey = keyInput?.value.trim();
    const groupId = Number(document.getElementById('proxyImportGroupId')?.value || 0);
    const result = document.getElementById('proxyPX6Result');
    const previewButton = document.getElementById('proxyPX6PreviewButton');
    const importButton = document.getElementById('proxyPX6ImportButton');
    if (!apiKey || (importNodes && !groupId)) {
        showStatus(importNodes ? '请选择目标代理组并填写 PX6 API Key' : '请填写 PX6 API Key', 'error');
        return;
    }
    if (previewButton.disabled) return;
    previewButton.disabled = importButton.disabled = true;
    result.textContent = importNodes ? '正在获取并导入已有代理…' : '正在验证 Key 并读取已有代理…';
    try {
        const response = await fetch(importNodes ? `./proxy-groups/${groupId}/px6` : './proxy-groups/px6/preview', {
            method: 'POST', headers: getAuthHeaders(), cache: 'no-store',
            body: JSON.stringify({api_key: apiKey,
                protocol: document.getElementById('proxyPX6Protocol').value,
                replace: Boolean(document.getElementById('proxyPX6Replace').checked),
                // 导入时把 key 加密存进服务端，后续每小时自动同步并换绑到期 IP。
                remember: importNodes})
        });
        const data = await response.json();
        if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'PX6 请求失败，请检查输入');
        result.replaceChildren();
        const summary = document.createElement('p');
        const syncInfo = data.sync && !data.sync.skipped
            ? ` 自动同步：换绑 ${data.sync.rebound || 0} 个到期账号，停用 ${data.sync.disabled_orphans || 0} 个旧节点。`
            : '';
        summary.textContent = importNodes
            ? `导入完成：新增 ${data.imported_count}，更新 ${data.updated_count}。已保存有明确到期时间的节点；请求前会检查到期时间，提前 24 小时切换到有效备用 IP。${data.key_saved ? ' API Key 已加密保存，服务每 ${Math.round((data.sync?.interval_seconds || 3600) / 60)} 分钟自动同步一次。' : ''}${syncInfo}`
            : `Key 验证成功，找到 ${data.count} 个有效代理。`;
        result.append(summary);
        if (data.items?.length) {
            const details = document.createElement('details');
            const heading = document.createElement('summary');
            heading.textContent = '查看 IP、协议和到期时间';
            const list = document.createElement('pre');
            list.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;max-height:240px;overflow:auto;';
            list.textContent = data.items.map(item => `${item.ip} · ${item.protocol.toUpperCase()} · ${item.country || '-'} · 到期 ${item.expires_at || '未知'}`).join('\n');
            details.append(heading, list);
            result.append(details);
        }
        if (importNodes) {
            keyInput.value = '';
            await loadProxyGroups({silent: true});
        }
    } catch (error) {
        result.textContent = error.message;
    } finally {
        previewButton.disabled = importButton.disabled = false;
    }
}

// Explicit preview shares the request transformer; no settings or prompts are saved.
let systemVowelPreviewRevision = 0;
function syncSystemObfuscationChoice() {
    const mode = document.getElementById('antigravitySystemObfuscationMode');
    if (!mode) return;
    document.querySelectorAll('[name="systemObfuscationChoice"]').forEach(input => {
        input.checked = input.value === mode.value;
        input.disabled = mode.disabled;
    });
    const descriptions = {
        off: '保留客户端原始文本。',
        full: '替换英文元音并附加解码说明，保留明确的输出要求和已声明的字段、枚举。',
        protected: '自动保留可识别的输出格式、代码、模板变量、路径和工具或环境章节。',
    };
    const hint = document.getElementById('systemObfuscationHint');
    if (hint) hint.textContent = descriptions[mode.value] || descriptions.off;
    const lock = document.getElementById('systemObfuscationLock');
    if (lock) lock.hidden = !mode.disabled;
}
function selectSystemObfuscationMode(value) {
    const mode = document.getElementById('antigravitySystemObfuscationMode');
    if (!mode || mode.disabled || !['off', 'full', 'protected'].includes(value)) return;
    mode.value = value;
    syncSystemObfuscationChoice();
    resetSystemVowelPreview();
}
function resetSystemVowelPreview() {
    systemVowelPreviewRevision++;
    const status = document.getElementById('systemVowelPreviewStatus');
    if (status) {
        status.textContent = '仅发送到本服务试算，不保存。';
        status.dataset.error = 'false';
    }
    const result = document.getElementById('systemVowelPreviewResult');
    if (result) result.hidden = true;
    for (const id of ['systemVowelPreviewOutput', 'systemVowelDecoderOutput']) {
        const output = document.getElementById(id);
        if (output) output.textContent = '';
    }
    const decoder = document.getElementById('systemVowelDecoderDetails');
    if (decoder) { decoder.hidden = true; decoder.open = false; }
}
async function updateSystemVowelPreview() {
    const input = document.getElementById('systemVowelPreviewInput');
    const output = document.getElementById('systemVowelPreviewOutput');
    const mode = document.getElementById('antigravitySystemObfuscationMode');
    const button = document.getElementById('systemVowelPreviewButton');
    const status = document.getElementById('systemVowelPreviewStatus');
    const result = document.getElementById('systemVowelPreviewResult');
    if (!input || !output || !mode || !button || !status || !result) return;
    resetSystemVowelPreview();
    const revision = systemVowelPreviewRevision;
    button.disabled = true;
    button.textContent = '正在生成…';
    status.textContent = '正在处理示例文本…';
    result.setAttribute('aria-busy', 'true');
    try {
        const response = await fetch('./config/system-obfuscation/preview', {
            method: 'POST', headers: {...getAuthHeaders(), 'Content-Type': 'application/json'},
            body: JSON.stringify({text: input.value, mode: mode.value}),
        });
        const data = await readJsonResponse(response, '预览失败');
        if (revision !== systemVowelPreviewRevision) return;
        output.textContent = data.client_text ?? data.text ?? '';
        const profiles = {generic: '通用规则', codex: 'Codex', claude_code: 'Claude Code', dsh: 'DSH', pi: 'Pi'};
        const profile = document.getElementById('systemVowelPreviewProfile');
        if (profile) profile.textContent = mode.value === 'protected' ? (profiles[data.profile] || '通用规则') : '';
        const decoder = document.getElementById('systemVowelDecoderDetails');
        const decoderOutput = document.getElementById('systemVowelDecoderOutput');
        if (decoder && decoderOutput) {
            decoder.hidden = !data.decoder;
            decoderOutput.textContent = data.decoder || '';
        }
        result.hidden = !input.value.trim();
        status.textContent = input.value.trim() ? '预览已生成，未保存设置。' : '输入为空，未添加额外说明。';
    } catch (error) {
        if (revision === systemVowelPreviewRevision) {
            status.textContent = `预览失败：${error.message}`;
            status.dataset.error = 'true';
        }
    } finally {
        result.removeAttribute('aria-busy');
        button.disabled = false;
        button.textContent = '生成预览';
    }
}
