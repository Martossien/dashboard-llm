        let isPaused = false;
        let refreshInterval;

        function escapeHtml(text) {
            const d = document.createElement('div');
            d.textContent = text;
            return d.innerHTML;
        }

        async function fetchData() {
            if (isPaused) return;
            
            try {
                const response = await fetch('/api/data');
                if (!response.ok) {
                    console.error('API returned status ' + response.status);
                    return;
                }
                const data = await response.json();
                updateDashboard(data);
            } catch (error) {
                console.error('Failed to fetch data:', error);
            }
        }

        function updateDashboard(data) {
            // Semantic convention:
            //   activeLlamaSvc — strictly llama-family backends (ik_llama.cpp, llama.cpp)
            //   activeLlmSvc — whichever LLM backend is active on port 8080 (any backend)
            //   isLlmGroupActive — at least one exclusive-group LLM is running
            const activeLlamaSvc = data.active_llama_service_name;
            const activeLlmSvc = data.active_llm_service_name;
            const activeServices = data.active_services || {};
            const isLlmGroupActive = Object.values(activeServices).some(k => k);
            const activeGroupKey = isLlmGroupActive ? Object.values(activeServices).find(k => k) : null;

            const serviceNames = data.service_names || {};
            const svcKeyByDisplay = {};
            for (const [k, v] of Object.entries(serviceNames)) {
                svcKeyByDisplay[v] = k;
            }
            const tokenRates = data.service_token_rates || {};

            document.getElementById('model-name').textContent = data.display_model_name || data.model_name || 'Unknown';
            document.getElementById('cpu-load').textContent = data.cpu.load + '%';

            document.getElementById('ram-usage').textContent = `${data.ram.used.toFixed(1)} / ${data.ram.total.toFixed(1)} GB`;
            document.getElementById('ram-percent').textContent = `${data.ram.percent.toFixed(1)}%`;

            const servicesStatus = document.getElementById('services-status');
            servicesStatus.innerHTML = '';
            let downCount = 0;
            for (const [service, status] of Object.entries(data.services)) {
                if (status === 'DOWN') { downCount++; continue; }
                const wrapper = document.createElement('div');
                wrapper.style.marginBottom = '8px';
                
                const badge = document.createElement('span');
                const badgeClass = status === 'UP' ? 'service-up'
                    : status === 'SLOW' ? 'service-slow'
                    : status === 'UNRESPONSIVE' ? 'service-unresponsive'
                    : status === 'LOADING' ? 'service-loading'
                    : 'service-down';
                badge.className = `service-badge ${badgeClass}`;
                const statusText = status === 'UP' ? 'ACTIVE' : status;
                badge.textContent = `${service}: ${statusText}`;
                wrapper.appendChild(badge);
                
                // Slots: exclusive to llama-family backends
                const isLlamaSvc = (service === activeLlamaSvc) && isLlmGroupActive;
                if (isLlamaSvc && status === 'UP') {
                    if (typeof data.slots_active === 'number' && typeof data.slots_total === 'number' && data.slots_total > 0) {
                        const slotsLine = document.createElement('div');
                        slotsLine.style.fontSize = '11px';
                        slotsLine.style.marginTop = '4px';
                        const slotsClass = data.slots_active < data.slots_total ? 'slot-available' : 'slot-full';
                        slotsLine.innerHTML = `Active Slots: <span class="${slotsClass}">${data.slots_active} / ${data.slots_total}</span>`;
                        wrapper.appendChild(slotsLine);
                    }
                }

                // Model name: display once for the active LLM service (any backend)
                const isActiveLlm = activeLlmSvc && (service === activeLlmSvc);
                if (isActiveLlm && (status === 'UP' || status === 'LOADING') && data.model_name && data.model_name !== 'Unknown') {
                    const modelName = document.createElement('div');
                    modelName.style.fontSize = '11px';
                    modelName.style.color = '#8b949e';
                    modelName.style.marginTop = '4px';
                    modelName.textContent = `Model: ${data.model_on_8080 || data.model_name}`;
                    wrapper.appendChild(modelName);
                }

                // Token rates: for any active service
                const svcKey = svcKeyByDisplay[service];
                if (svcKey && tokenRates[svcKey] && (status === 'UP' || status === 'SLOW' || status === 'LOADING')) {
                    const rates = tokenRates[svcKey];
                    const hasPrompt = rates.prompt != null && Number.isFinite(rates.prompt);
                    const hasGen = rates.generation != null && Number.isFinite(rates.generation);
                    if (hasPrompt || hasGen) {
                        const speedLine = document.createElement('div');
                        speedLine.style.fontSize = '11px';
                        speedLine.style.color = '#8b949e';
                        speedLine.style.marginTop = '4px';
                        const promptText = hasPrompt ? `${rates.prompt.toFixed(2)} tok/s` : 'n/a';
                        const genText = hasGen ? `${rates.generation.toFixed(2)} tok/s` : 'n/a';
                        speedLine.textContent = `Prompt: ${promptText} | Gen: ${genText}`;
                        wrapper.appendChild(speedLine);
                    }
                }

                // Loading state: exclusive to llama-family backends
                if (isLlamaSvc && data.llama_state === 'LOADING') {
                    const loadingLine = document.createElement('div');
                    loadingLine.style.fontSize = '11px';
                    loadingLine.style.color = '#8b949e';
                    loadingLine.style.marginTop = '4px';
                    const elapsed = formatDuration(data.llama_loading_seconds);
                    const eta = data.llama_eta_seconds === null ? 'n/a' : formatDuration(data.llama_eta_seconds);
                    loadingLine.textContent = `Loading: ${elapsed} elapsed | ETA: ${eta}`;
                    wrapper.appendChild(loadingLine);
                }

                // Client IPs: for the active LLM service (any backend)
                if (isActiveLlm && data.client_ips && data.client_ips.length > 0) {
                    const lastIp = data.client_ips[data.client_ips.length - 1];
                    const ipLine = document.createElement('div');
                    ipLine.style.fontSize = '11px';
                    ipLine.style.color = '#58a6ff';
                    ipLine.style.marginTop = '4px';
                    ipLine.innerHTML = `<strong>Last Client IP:</strong> ${escapeHtml(lastIp)}`;
                    wrapper.appendChild(ipLine);
                }

                servicesStatus.appendChild(wrapper);
            }
            if (downCount > 0) {
                const downLine = document.createElement('div');
                downLine.style.fontSize = '11px';
                downLine.style.color = '#484f58';
                downLine.style.marginTop = '6px';
                downLine.textContent = downCount + ' service' + (downCount > 1 ? 's' : '') + ' DOWN';
                servicesStatus.appendChild(downLine);
            }

            const gpuCards = document.getElementById('gpu-cards');
            gpuCards.innerHTML = '';
            data.gpus.forEach(gpu => {
                const vramPercent = gpu.memory.total > 0 ? (gpu.memory.used / gpu.memory.total) * 100 : 0;
                const vramClass = vramPercent > vramDanger ? 'danger' : vramPercent > vramWarning ? 'warning' : '';
                
                const powerPercent = gpu.power_limit > 0 ? (gpu.power / gpu.power_limit) * 100 : 0;
                const powerClass = powerPercent > powerDanger ? 'danger' : powerPercent > powerWarning ? 'warning' : '';
                
                const card = document.createElement('div');
                card.className = 'gpu-card';
                card.setAttribute('data-gpu', gpu.id);
                card.innerHTML = `
                    <h3>${escapeHtml(gpu.name)} (ID: ${escapeHtml(String(gpu.id))})</h3>
                    <div class="gpu-stats">
                        <div class="gpu-stat">Temp: ${gpu.temp}&deg;C</div>
                        <div class="gpu-stat">Fan: ${gpu.fan}%</div>
                        <div class="gpu-stat">GPU Util: ${gpu.gpu_util}%</div>
                    </div>
                    <div class="power-gauge">
                        <div class="gpu-stat">Power Draw: ${gpu.power.toFixed(1)}W / ${gpu.power_limit}W</div>
                        <div class="power-bar">
                            <div class="power-fill ${powerClass}" style="width: ${powerPercent}%"></div>
                        </div>
                        <div class="power-text">${powerPercent.toFixed(1)}% of limit</div>
                    </div>
                    <div style="margin-top: 15px;">
                        <div class="gpu-stat">GPU Utilization: ${gpu.gpu_util}%</div>
                        <div class="progress-bar">
                            <div class="progress-fill" style="width: ${gpu.gpu_util}%"></div>
                        </div>
                    </div>
                    <div style="margin-top: 10px;">
                        <div class="gpu-stat">VRAM: ${gpu.memory.used.toFixed(1)} / ${gpu.memory.total.toFixed(1)} GiB</div>
                        <div class="progress-bar">
                            <div class="progress-fill ${vramClass}" style="width: ${vramPercent}%"></div>
                        </div>
                        <div style="margin-top: 5px; font-size: 12px;">VRAM: ${vramPercent.toFixed(1)}%</div>
                    </div>
                    ${gpu.sm_clock != null ? '<div class="gpu-stat" style="margin-top:8px;">SM: ' + gpu.sm_clock + ' MHz' + (gpu.throttled ? ' <span class="gpu-warn">\u26A0 throttled</span>' : '') + '</div>' : ''}
                    ${gpu.mem_clock != null ? '<div class="gpu-stat">Mem: ' + gpu.mem_clock + ' MHz</div>' : ''}
                    ${gpu.vram_temp != null ? '<div class="gpu-stat">VRAM Temp: ' + gpu.vram_temp.toFixed(0) + '\u00B0C</div>' : ''}
                    ${gpu.encoder_util != null ? '<div class="gpu-stat">Enc: ' + gpu.encoder_util + '% / Dec: ' + (gpu.decoder_util || 0) + '%</div>' : ''}
                `;
                gpuCards.appendChild(card);
            });

            updateLogTabs(data);
            // F12: Dynamic title, F16: GPU summary, F11: Threshold alerts
            updateTabTitle(data);
            updateGpuSummary(data);
            applyThresholdAlerts(data);
        }

        function updateLogTabs(data) {
            const panelsContainer = document.getElementById('logs-panels');
            const serviceOrder = data.service_order || Object.keys(data.service_logs || {});
            const serviceNames = data.service_names || {};
            const serviceLogs = data.service_logs || {};

            const existingPanels = panelsContainer.querySelectorAll('.logs-panel');
            const existingKeys = Array.from(existingPanels).map(p => p.dataset.service);
            const newKeys = serviceOrder;

            if (JSON.stringify(existingKeys) !== JSON.stringify(newKeys)) {
                panelsContainer.innerHTML = '';
            }

            serviceOrder.forEach(svcKey => {
                const logs = serviceLogs[svcKey] || [];
                const svcName = serviceNames[svcKey] || svcKey;
                const svcStatus = data.services[svcName] || 'DOWN';
                const isUp = svcStatus === 'UP' || svcStatus === 'ACTIVE' || svcStatus === 'SLOW';
                const isLoading = svcStatus === 'LOADING';
                let dotColor = '#da3633';
                if (isUp) dotColor = '#238636';
                else if (isLoading) dotColor = '#d29922';

                let panel = panelsContainer.querySelector(`[data-service="${svcKey}"]`);
                const logContent = logs.join(String.fromCharCode(10));

                if (!panel) {
                    panel = document.createElement('div');
                    panel.className = 'logs-panel';
                    panel.dataset.service = svcKey;
                    const header = document.createElement('div');
                    header.className = 'logs-panel-header';
                    const dot = document.createElement('span');
                    dot.className = 'tab-dot';
                    dot.innerHTML = '&#9679;';
                    dot.style.color = dotColor;
                    dot.dataset.role = 'dot';
                    const name = document.createElement('span');
                    name.className = 'panel-name';
                    name.textContent = svcName;
                    header.appendChild(dot);
                    header.appendChild(name);
                    panel.appendChild(header);
                    const logDiv = document.createElement('div');
                    logDiv.className = 'logs-container';
                    panel.appendChild(logDiv);
                    panelsContainer.appendChild(panel);
                }

                const dot = panel.querySelector('[data-role="dot"]');
                if (dot) dot.style.color = dotColor;

                const logDiv = panel.querySelector('.logs-container');
                if (!logDiv) return;
                const wasAtBottom = logDiv.scrollTop + logDiv.clientHeight >= logDiv.scrollHeight - 20;
                const prevContent = logDiv._prevContent || '';
                if (logContent !== prevContent) {
                    logDiv.textContent = '';
                    logs.forEach(log => {
                        const line = document.createElement('div');
                        line.className = 'log-line';
                        line.textContent = log;
                        logDiv.appendChild(line);
                    });
                    logDiv._prevContent = logContent;
                }
                if (wasAtBottom) {
                    logDiv.scrollTop = logDiv.scrollHeight;
                }
            });
        }

        document.getElementById('pause-btn').addEventListener('click', function() {
            isPaused = !isPaused;
            this.textContent = isPaused ? 'Resume Refresh' : 'Pause Refresh';
            this.classList.toggle('paused', isPaused);
        });

        function formatDuration(seconds) {
            if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return 'n/a';
            const total = Math.max(0, Math.round(seconds));
            const hours = Math.floor(total / 3600);
            const minutes = Math.floor((total % 3600) / 60);
            const secs = total % 60;
            if (hours > 0) {
                return `${hours}:${String(minutes).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
            }
            return `${minutes}:${String(secs).padStart(2, '0')}`;
        }

        const _cfg = window.DASHBOARD_CONFIG || {};
        const vramWarning = _cfg.vramWarningPercent || 70;
        const vramDanger = _cfg.vramDangerPercent || 90;
        const powerWarning = _cfg.powerWarningPercent || 70;
        const powerDanger = _cfg.powerDangerPercent || 90;

        // F12: Dynamic tab title
        function updateTabTitle(data) {
            const model = data.model_name && data.model_name !== 'Unknown' ? data.model_name : null;
            const downCount = Object.values(data.services || {}).filter(s => s === 'DOWN').length;
            if (model) {
                document.title = model + ' — Dashboard';
            } else if (downCount > 0) {
                document.title = '\u26A0 ' + downCount + ' DOWN — Dashboard';
            } else {
                document.title = 'System & AI Dashboard';
            }
        }

        // F16: Multi-GPU aggregate summary
        function updateGpuSummary(data) {
            const gpus = data.gpus || [];
            let existing = document.getElementById('gpu-summary');
            if (gpus.length <= 1) {
                if (existing) existing.remove();
                return;
            }
            if (!existing) {
                existing = document.createElement('div');
                existing.id = 'gpu-summary';
                existing.style.cssText = 'text-align:center;color:#8b949e;font-size:12px;margin-bottom:10px;';
                const gpuSection = document.getElementById('gpu-cards');
                if (gpuSection) gpuSection.parentNode.insertBefore(existing, gpuSection);
            }
            let totalVram = 0, totalPower = 0, maxTemp = 0;
            gpus.forEach(g => {
                if (g.memory) totalVram += g.memory.used || 0;
                totalPower += g.power || 0;
                if (g.temp > maxTemp) maxTemp = g.temp;
            });
            let totalVramGb = 0;
            gpus.forEach(g => { if (g.memory) totalVramGb += g.memory.total || 0; });
            existing.textContent = gpus.length + ' GPU · VRAM: ' + totalVram.toFixed(1) + ' / ' + totalVramGb.toFixed(0) + ' GiB · Temp max: ' + maxTemp + '\u00B0C · Power: ' + totalPower.toFixed(0) + 'W';
        }

        // F11: Visual alerts — apply threshold-based coloring
        function applyThresholdAlerts(data) {
            const gpus = data.gpus || [];
            const dVram = vramDanger || 90, wVram = vramWarning || 70;
            const dPower = powerDanger || 90, wPower = powerWarning || 70;
            gpus.forEach((gpu) => {
                const vramPct = gpu.memory && gpu.memory.total > 0 ? (gpu.memory.used / gpu.memory.total) * 100 : 0;
                const powerPct = gpu.power_limit > 0 ? (gpu.power / gpu.power_limit) * 100 : 0;
                const card = document.querySelector('.gpu-card[data-gpu="' + escAttr(String(gpu.id)) + '"]');
                if (!card) return;
                if (vramPct > dVram || powerPct > dPower) card.style.borderColor = '#da3633';
                else if (vramPct > wVram || powerPct > wPower) card.style.borderColor = '#d29922';
                else card.style.borderColor = '#238636';
            });

            updateGpuProcesses(data);
        }

        refreshInterval = setInterval(fetchData, (_cfg.refreshIntervalMs || 1000));
        fetchData();

        function updateGpuProcesses(data) {
            const section = document.getElementById('gpu-processes-section');
            const tbody = document.getElementById('gpu-processes-body');
            const summary = document.getElementById('gpu-process-summary');
            const processes = data.gpu_processes || [];
            const count = data.gpu_process_count || 0;
            const total = data.gpu_process_vram_total_mib || 0;

            if (!section || !tbody) return;
            if (!processes.length) {
                section.style.display = '';
                tbody.textContent = '';
                const row = document.createElement('tr');
                const cell = document.createElement('td');
                cell.colSpan = 7;
                cell.textContent = 'No GPU processes detected';
                row.appendChild(cell);
                tbody.appendChild(row);
                if (summary) summary.textContent = '0 process — 0 MiB VRAM';
                return;
            }

            section.style.display = '';
            if (summary) summary.textContent = count + ' process' + (count !== 1 ? 'es' : '') + ' — ' + total.toFixed(0) + ' MiB VRAM';

            tbody.textContent = '';
            processes.forEach(function(p) {
                const tr = document.createElement('tr');
                const idx = p.gpu_index != null ? String(p.gpu_index) : '-';
                const vram = p.used_vram_mib != null ? p.used_vram_mib.toFixed(0) + ' MiB' : '-';
                const service = p.service_guess || 'unknown';
                const cmd = p.command || '';
                const user = p.username || '-';

                const cells = [
                    { content: idx },
                    { content: String(p.pid) },
                    { content: p.process_name || '' },
                    { content: service, badge: true },
                    { content: user },
                    { content: vram },
                    { content: cmd, cls: 'gpu-process-command', title: cmd }
                ];

                cells.forEach(function(cellDef) {
                    const td = document.createElement('td');
                    if (cellDef.badge) {
                        const span = document.createElement('span');
                        span.className = 'gpu-process-service-badge ' + safeServiceClass(service);
                        span.textContent = service;
                        td.appendChild(span);
                    } else {
                        td.textContent = cellDef.content;
                    }
                    if (cellDef.cls) td.className = cellDef.cls;
                    if (cellDef.title) td.title = cellDef.title;
                    tr.appendChild(td);
                });

                tbody.appendChild(tr);
            });
        }

        function safeServiceClass(service) {
            const cfg = window.DASHBOARD_SERVICE_KEYS || [];
            const allowed = cfg.concat(['python', 'unknown']);
            return allowed.includes(service) ? service : 'unknown';
        }

        function escHtml(s) {
            const d = document.createElement('div');
            d.textContent = s;
            return d.innerHTML;
        }

        function escAttr(s) {
            return (s || '').replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/'/g, '&#39;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        }
