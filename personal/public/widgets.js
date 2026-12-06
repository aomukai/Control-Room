// Ported from the original Workbench widget module in legacy/writing-ide.
(function() {
    'use strict';

    const element = id => document.getElementById(id);
    const escapeHtml = text => String(text ?? '').replace(/[&<>"']/g, char =>
        ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char]);
    const safeNumber = (value, fallback, min, max) =>
        Number.isFinite(value) && value >= min && value <= max ? Math.round(value) : fallback;

    class WidgetRegistry {
        constructor() {
            this.widgets = new Map();
        }

        register(manifest, implementation = Widget) {
            if (!/^[A-Za-z0-9_-]{1,128}$/.test(manifest.id) || typeof implementation !== 'function') {
                throw new Error('Invalid widget registration.');
            }
            this.widgets.set(manifest.id, { ...manifest, implementation });
        }

        get(widgetId) {
            return this.widgets.get(widgetId);
        }

        list() {
            return Array.from(this.widgets.values());
        }

        createInstance(widgetId, settings = {}) {
            const manifest = this.get(widgetId);
            if (!manifest) throw new Error(`Widget not found: ${widgetId}`);

            const defaultSettings = this.getDefaultSettings(manifest);
            const defaultSize = this.getDefaultDimensions(manifest.size?.default);

            return {
                instanceId: this.generateId(),
                widgetId,
                x: 0,  // Will be set by findNonOverlappingPosition
                y: 0,
                width: defaultSize.width,
                height: defaultSize.height,
                settings: { ...defaultSettings, ...settings }
            };
        }

        getDefaultDimensions(sizeClass) {
            const sizes = {
                small: { width: 280, height: 220 },
                medium: { width: 380, height: 300 },
                large: { width: 520, height: 380 }
            };
            return sizes[sizeClass] || sizes.small;
        }

        getDefaultSettings(manifest) {
            if (!manifest.settings) return {};
            const defaults = {};
            for (const [key, config] of Object.entries(manifest.settings)) {
                defaults[key] = config.default;
            }
            return defaults;
        }

        generateId() {
            return 'widget-' + crypto.randomUUID();
        }
    }

    // Widget Base Class - all widgets extend this
    class Widget {
        constructor(instance, manifest) {
            this.instance = instance;
            this.manifest = manifest;
            this.container = null;
            this.mounted = false;
            this.isFocused = false; // Cinema mode flag
        }

        async mount(container) {
            this.container = container;
            await this.render();
            this.attachEventListeners();
            this.mounted = true;
        }

        async unmount() {
            this.detachEventListeners();
            this.container = null;
            this.mounted = false;
        }

        async render() {
            // Default implementation - subclasses override
            if (!this.container) return;
            this.container.innerHTML = `
                <div class="widget-content">
                    <p>${escapeHtml(this.manifest.name)}</p>
                </div>
            `;
        }

        // Render enhanced focused version (cinema mode)
        // Subclasses can override for custom focused views
        async renderFocused(container) {
            // Store original state for restoration
            this._originalContainer = this.container;
            this.container = container;
            this.isFocused = true;
            await this.render();
            this.attachEventListeners();
            // Note: container and isFocused remain set for modal lifetime
            // Call exitFocusMode() when modal closes
        }

        // Called when focus modal closes to restore widget state
        exitFocusMode() {
            if (this._originalContainer) {
                this.container = this._originalContainer;
                this._originalContainer = null;
            }
            this.isFocused = false;
        }

        async update(newSettings) {
            this.instance.settings = { ...this.instance.settings, ...newSettings };
            await this.render();
            this.saveToDashboard();
        }

        attachEventListeners() {}
        detachEventListeners() {}

        saveToDashboard() {
            if (window.dashboardState) {
                window.dashboardState.saveWidget(this.instance);
            }
        }
    }

    // Quick Notes Widget - simple text editor with auto-save
    class QuickNotesWidget extends Widget {
        constructor(instance, manifest) {
            super(instance, manifest);
            this.saveTimeout = null;
        }

        async render() {
            if (!this.container) return;

            const content = typeof this.instance.settings.content === 'string' ? this.instance.settings.content : '';
            const showPreview = this.instance.settings.showPreview === true;
            const lastModified = safeNumber(this.instance.settings.lastModified, 0, 0, Number.MAX_SAFE_INTEGER);

            // Enhanced focused view: side-by-side editor and preview
            if (this.isFocused) {
                this.container.innerHTML = `
                    <div class="widget-quick-notes widget-quick-notes-focused">
                        <div class="widget-quick-notes-toolbar">
                            <span class="widget-quick-notes-meta">
                                ${content.length} chars
                                ${lastModified ? '· ' + this.formatTimeAgo(lastModified) : ''}
                            </span>
                        </div>
                        <div class="widget-quick-notes-split">
                            <div class="widget-quick-notes-split-pane">
                                <div class="widget-quick-notes-pane-label">Edit</div>
                                <textarea class="widget-quick-notes-textarea" placeholder="Jot down your thoughts...">${escapeHtml(content)}</textarea>
                            </div>
                            <div class="widget-quick-notes-split-pane">
                                <div class="widget-quick-notes-pane-label">Preview</div>
                                <div class="widget-quick-notes-preview markdown-body">${this.renderMarkdown(content)}</div>
                            </div>
                        </div>
                    </div>
                `;
                return;
            }

            this.container.innerHTML = `
                <div class="widget-quick-notes">
                    <div class="widget-quick-notes-toolbar">
                        <button class="widget-quick-notes-toggle" type="button" title="Toggle Preview">
                            ${showPreview ? '📝 Edit' : '👁️ Preview'}
                        </button>
                        <span class="widget-quick-notes-meta">
                            ${content.length} chars
                            ${lastModified ? '· ' + this.formatTimeAgo(lastModified) : ''}
                        </span>
                    </div>
                    ${showPreview ?
                        `<div class="widget-quick-notes-preview markdown-body">${this.renderMarkdown(content)}</div>` :
                        `<textarea class="widget-quick-notes-textarea" placeholder="Jot down your thoughts...">${escapeHtml(content)}</textarea>`
                    }
                </div>
            `;
        }

        attachEventListeners() {
            if (!this.container) return;

            const toggleBtn = this.container.querySelector('.widget-quick-notes-toggle');
            if (toggleBtn) {
                toggleBtn.addEventListener('click', () => {
                    this.instance.settings.showPreview = !this.instance.settings.showPreview;
                    this.saveToDashboard();
                    this.render();
                    this.attachEventListeners();
                });
            }

            const textarea = this.container.querySelector('.widget-quick-notes-textarea');
            if (textarea) {
                textarea.setAttribute('aria-label', 'Note');
                textarea.addEventListener('blur', () => this.flushSave());
                textarea.addEventListener('input', (e) => {
                    this.handleContentChange(e.target.value);
                    // Live preview update in focused mode
                    if (this.isFocused) {
                        const preview = this.container.querySelector('.widget-quick-notes-preview');
                        if (preview) {
                            preview.innerHTML = this.renderMarkdown(e.target.value);
                        }
                    }
                });
            }
        }

        handleContentChange(content) {
            this.instance.settings.content = content;
            this.instance.settings.lastModified = Date.now();

            // Debounced save
            clearTimeout(this.saveTimeout);
            this.saveTimeout = setTimeout(() => {
                this.flushSave();
                // Update the meta display
                const meta = this.container?.querySelector('.widget-quick-notes-meta');
                if (meta) {
                    meta.innerHTML = `${content.length} chars · just now`;
                }
            }, 500);
        }

        flushSave() {
            if (!this.saveTimeout) return;
            clearTimeout(this.saveTimeout);
            this.saveTimeout = null;
            this.saveToDashboard();
        }

        detachEventListeners() {
            this.flushSave();
        }

        renderMarkdown(text) {
            if (!text) return '<p class="widget-quick-notes-empty">Nothing here yet...</p>';
            return window.Markdown.render(text);
        }

        formatTimeAgo(timestamp) {
            const seconds = Math.floor((Date.now() - timestamp) / 1000);
            if (seconds < 60) return 'just now';
            if (seconds < 3600) return Math.floor(seconds / 60) + 'm ago';
            if (seconds < 86400) return Math.floor(seconds / 3600) + 'h ago';
            return Math.floor(seconds / 86400) + 'd ago';
        }
    }
    // Warmth Widget - Color temperature control
    class WarmthWidget extends Widget {
        constructor(instance, manifest) {
            super(instance, manifest);
            this.PRESETS = {
                cool: { value: -60, label: 'Cool', icon: '❄️' },
                neutral: { value: 0, label: 'Neutral', icon: '⚖️' },
                warm: { value: 40, label: 'Warm', icon: '☀️' },
                sunset: { value: 70, label: 'Sunset', icon: '🌅' }
            };
        }

        loadValue() {
            return safeNumber(this.instance.settings.value, 0, -100, 100);
        }

        saveValue(value) {
            this.instance.settings.value = value;
            this.saveToDashboard();
        }

        getActivePreset(value) {
            for (const [key, preset] of Object.entries(this.PRESETS)) {
                if (Math.abs(preset.value - value) <= 5) {
                    return key;
                }
            }
            return null;
        }

        async render() {
            if (!this.container) return;

            const currentValue = this.loadValue();

            this.container.innerHTML = `
                <div class="widget-warmth">
                    <div class="widget-warmth-header">
                        <span class="widget-warmth-icon">🎨</span>
                        <span class="widget-warmth-title">Color Warmth</span>
                    </div>
                    <div class="widget-warmth-slider-row">
                        <span class="widget-warmth-label-left">❄️</span>
                        <input type="range"
                               class="widget-warmth-slider"
                               min="-100"
                               max="100"
                               value="${currentValue}"
                               aria-label="Color warmth">
                        <span class="widget-warmth-label-right">🔥</span>
                    </div>
                    <div class="widget-warmth-value">${currentValue > 0 ? '+' : ''}${currentValue}</div>
                    <div class="widget-warmth-presets">
                        ${Object.entries(this.PRESETS).map(([key, preset]) => `
                            <button class="widget-warmth-preset ${this.getActivePreset(currentValue) === key ? 'active' : ''}"
                                    data-preset="${key}"
                                    title="${preset.label}">
                                ${preset.icon}
                            </button>
                        `).join('')}
                    </div>
                </div>
            `;
        }

        attachEventListeners() {
            if (!this.container) return;

            const slider = this.container.querySelector('.widget-warmth-slider');
            if (slider) {
                slider.addEventListener('input', (e) => {
                    const value = parseInt(e.target.value, 10);
                    if (window.applyWarmth) window.applyWarmth(value);
                    this.updateDisplay(value);
                });

                slider.addEventListener('change', (e) => {
                    const value = parseInt(e.target.value, 10);
                    this.saveValue(value);
                });
            }

            // Preset buttons
            this.container.querySelectorAll('.widget-warmth-preset').forEach(btn => {
                btn.addEventListener('click', () => {
                    const presetKey = btn.dataset.preset;
                    const preset = this.PRESETS[presetKey];
                    if (preset && slider) {
                        slider.value = preset.value;
                        if (window.applyWarmth) window.applyWarmth(preset.value);
                        this.updateDisplay(preset.value);
                        this.saveValue(preset.value);
                    }
                });
            });
        }

        updateDisplay(value) {
            const valueEl = this.container.querySelector('.widget-warmth-value');
            if (valueEl) {
                valueEl.textContent = `${value > 0 ? '+' : ''}${value}`;
            }

            // Update preset buttons
            const activePreset = this.getActivePreset(value);
            this.container.querySelectorAll('.widget-warmth-preset').forEach(btn => {
                btn.classList.toggle('active', btn.dataset.preset === activePreset);
            });
        }
    }
    // Ambient Sound Widget - Background soundscapes
    class AmbientSoundWidget extends Widget {
        constructor(instance, manifest) {
            super(instance, manifest);
            this.audioElements = new Map(); // filename -> Audio element
            this.activeSounds = new Set();  // Currently playing sounds
            const savedVolume = instance.settings.volume;
            this.volume = Number.isFinite(savedVolume) && savedVolume >= 0 && savedVolume <= 1 ? savedVolume : 0.5;
            // Default icons for common sound types
            this.SOUND_ICONS = {
                'rain': '🌧️',
                'thunder': '⛈️',
                'storm': '⛈️',
                'typhoon': '🌀',
                'fire': '🔥',
                'fireplace': '🔥',
                'forest': '🌲',
                'garden': '🌿',
                'ocean': '🌊',
                'waves': '🌊',
                'cafe': '☕',
                'coffee': '☕',
                'wind': '💨',
                'chime': '🎐',
                'birds': '🐦',
                'summer': '☀️',
                'night': '🌙',
                'crickets': '🦗',
                'river': '🏞️',
                'stream': '🏞️',
                'default': '🎵'
            };
        }

        getIconForSound(displayName) {
            const nameLower = displayName.toLowerCase();
            for (const [key, icon] of Object.entries(this.SOUND_ICONS)) {
                if (nameLower.includes(key)) {
                    return icon;
                }
            }
            return this.SOUND_ICONS.default;
        }

        async render() {
            const container = this.container;
            if (!container) return;

            // Show loading state
            this.container.innerHTML = `
                <div class="widget-ambient-sound">
                    <div class="widget-ambient-loading">Loading sounds...</div>
                </div>
            `;

            // Fetch available sounds from API
            try {
                const response = await fetch('/api/ambient-sounds', { cache: 'no-store' });
                if (!response.ok) throw new Error();
                const data = await response.json();
                if (this.container !== container) return;
                const files = data.sounds.filter(sound => /^[a-z0-9-]+\.mp3$/.test(sound.filename)
                    && typeof sound.name === 'string' && sound.path === '/original/audio/' + sound.filename);

                if (files.length === 0) {
                    this.container.innerHTML = `
                        <div class="widget-ambient-sound">
                            <div class="widget-ambient-empty">
                                <div class="widget-ambient-empty-icon">🎵</div>
                                <div class="widget-ambient-empty-text">No sounds found</div>
                            </div>
                        </div>
                    `;
                    return;
                }

                this.container.innerHTML = `
                    <div class="widget-ambient-sound">
                        <div class="widget-ambient-grid">
                            ${files.map(file => `
                                <button type="button" class="widget-ambient-btn ${this.activeSounds.has(file.filename) ? 'active' : ''}"
                                        data-filename="${escapeHtml(file.filename)}"
                                        data-path="${escapeHtml(file.path)}"
                                        title="${escapeHtml(file.name)}" aria-pressed="${this.activeSounds.has(file.filename)}">
                                    <span class="widget-ambient-btn-icon">${this.getIconForSound(file.name)}</span>
                                    <span class="widget-ambient-btn-label">${escapeHtml(file.name)}</span>
                                </button>
                            `).join('')}
                        </div>
                        <div class="widget-ambient-controls">
                            <div class="widget-ambient-volume-row">
                                <span class="widget-ambient-volume-icon">🔈</span>
                                <input type="range"
                                       class="widget-ambient-volume"
                                       min="0"
                                       max="100"
                                       value="${Math.round(this.volume * 100)}"
                                       aria-label="Volume">
                                <span class="widget-ambient-volume-icon">🔊</span>
                            </div>
                            <div class="widget-ambient-status" role="status">
                                ${this.activeSounds.size > 0
                                    ? `Playing ${this.activeSounds.size} sound${this.activeSounds.size > 1 ? 's' : ''}`
                                    : 'Click a sound to play'}
                            </div>
                        </div>
                    </div>
                `;

            } catch {
                if (this.container !== container) return;
                this.container.innerHTML = `
                    <div class="widget-ambient-sound">
                        <div class="widget-ambient-empty">
                            <div class="widget-ambient-empty-icon">⚠️</div>
                            <div class="widget-ambient-empty-text">Failed to load sounds</div>
                        </div>
                    </div>
                `;
            }
        }

        attachEventListeners() {
            if (!this.container) return;

            // Sound buttons
            this.container.querySelectorAll('.widget-ambient-btn').forEach(btn => {
                btn.addEventListener('click', async () => {
                    const filename = btn.dataset.filename;
                    const path = btn.dataset.path;

                    btn.disabled = true;
                    try {
                        if (this.activeSounds.has(filename)) this.stopSound(filename);
                        else await this.playSound(filename, path);
                        const playing = this.activeSounds.has(filename);
                        btn.classList.toggle('active', playing);
                        btn.setAttribute('aria-pressed', String(playing));
                        this.updateStatus();
                        this.saveState();
                    } catch {
                        this.updateStatus('This sound could not play.');
                    } finally {
                        btn.disabled = false;
                    }
                });
            });

            // Volume slider
            const volumeSlider = this.container.querySelector('.widget-ambient-volume');
            if (volumeSlider) {
                volumeSlider.addEventListener('input', (e) => {
                    this.volume = parseInt(e.target.value, 10) / 100;
                    this.updateAllVolumes();
                });

                volumeSlider.addEventListener('change', () => {
                    this.saveState();
                });
            }
        }

        async playSound(filename, path) {
            // Create audio element if it doesn't exist
            if (!this.audioElements.has(filename)) {
                const audio = new Audio(path);
                audio.loop = true;
                audio.volume = this.volume;
                this.audioElements.set(filename, audio);
            }

            const audio = this.audioElements.get(filename);
            audio.volume = this.volume;
            await audio.play();
            if (this.audioElements.get(filename) === audio) this.activeSounds.add(filename);
        }

        stopSound(filename) {
            const audio = this.audioElements.get(filename);
            if (audio) {
                audio.pause();
                audio.currentTime = 0;
            }
            this.activeSounds.delete(filename);
        }

        updateAllVolumes() {
            for (const audio of this.audioElements.values()) {
                audio.volume = this.volume;
            }
        }

        updateStatus(message) {
            const statusEl = this.container?.querySelector('.widget-ambient-status');
            if (statusEl) {
                statusEl.textContent = message || (this.activeSounds.size > 0
                    ? `Playing ${this.activeSounds.size} sound${this.activeSounds.size > 1 ? 's' : ''}`
                    : 'Click a sound to play');
            }
        }

        saveState() {
            this.instance.settings.activeSounds = Array.from(this.activeSounds);
            this.instance.settings.volume = this.volume;
            this.saveToDashboard();
        }

        async unmount() {
            // Stop all sounds when widget is removed
            for (const audio of this.audioElements.values()) {
                audio.pause();
                audio.currentTime = 0;
            }
            this.audioElements.clear();
            this.activeSounds.clear();
            await super.unmount();
        }
    }

    // Pomodoro Timer Widget - Focus timer with work/break cycles
    class PomodoroWidget extends Widget {
        constructor(instance, manifest) {
            super(instance, manifest);
            this.workMinutes = safeNumber(instance.settings.workMinutes, 25, 1, 240);
            this.breakMinutes = safeNumber(instance.settings.breakMinutes, 5, 1, 240);
            this.longBreakMinutes = safeNumber(instance.settings.longBreakMinutes, 15, 1, 240);
            this.sessionsUntilLongBreak = safeNumber(instance.settings.sessionsUntilLongBreak, 4, 1, 20);

            this.isBreak = instance.settings.isBreak === true;
            this.deadline = safeNumber(instance.settings.deadline, 0, 0, Number.MAX_SAFE_INTEGER);
            this.timeRemaining = this.deadline ? Math.max(0, Math.ceil((this.deadline - Date.now()) / 1000))
                : safeNumber(instance.settings.timeRemaining, (this.isBreak ? this.breakMinutes : this.workMinutes) * 60, 0, 14400);
            this.isRunning = Boolean(this.deadline);
            this.completedSessions = safeNumber(instance.settings.completedSessions, 0, 0, 10000);
            this.intervalId = null;
        }

        async mount(container) {
            await super.mount(container);
            if (this.isRunning) {
                this.intervalId = setInterval(() => this.tick(), 1000);
                this.tick();
            }
        }

        async render() {
            if (!this.container) return;

            const minutes = Math.floor(this.timeRemaining / 60);
            const seconds = this.timeRemaining % 60;
            const timeStr = `${minutes.toString().padStart(2, '0')}:${seconds.toString().padStart(2, '0')}`;
            const modeLabel = this.isBreak ? 'Break' : 'Focus';
            const modeClass = this.isBreak ? 'break' : 'focus';

            this.container.innerHTML = `
                <div class="widget-pomodoro ${modeClass}">
                    <div class="widget-pomodoro-display">
                        <div class="widget-pomodoro-mode">${modeLabel}</div>
                        <div class="widget-pomodoro-time">${timeStr}</div>
                        <div class="widget-pomodoro-sessions">
                            ${this.renderSessionDots()}
                        </div>
                    </div>
                    <div class="widget-pomodoro-controls">
                        <button class="widget-pomodoro-btn widget-pomodoro-start" title="${this.isRunning ? 'Pause' : 'Start'}">
                            ${this.isRunning ? '⏸' : '▶'}
                        </button>
                        <button class="widget-pomodoro-btn widget-pomodoro-reset" title="Reset">
                            ↺
                        </button>
                        <button class="widget-pomodoro-btn widget-pomodoro-skip" title="Skip to ${this.isBreak ? 'Focus' : 'Break'}">
                            ⏭
                        </button>
                    </div>
                </div>
            `;
        }

        renderSessionDots() {
            const dots = [];
            for (let i = 0; i < this.sessionsUntilLongBreak; i++) {
                const filled = i < (this.completedSessions % this.sessionsUntilLongBreak);
                dots.push(`<span class="widget-pomodoro-dot ${filled ? 'filled' : ''}"></span>`);
            }
            return dots.join('');
        }

        attachEventListeners() {
            if (!this.container) return;

            const startBtn = this.container.querySelector('.widget-pomodoro-start');
            const resetBtn = this.container.querySelector('.widget-pomodoro-reset');
            const skipBtn = this.container.querySelector('.widget-pomodoro-skip');

            if (startBtn) {
                startBtn.addEventListener('click', () => this.toggleTimer());
            }
            if (resetBtn) {
                resetBtn.addEventListener('click', () => this.resetTimer());
            }
            if (skipBtn) {
                skipBtn.addEventListener('click', () => this.skipPhase());
            }
        }

        toggleTimer() {
            if (this.isRunning) {
                this.pauseTimer();
            } else {
                this.startTimer();
            }
        }

        startTimer() {
            if (this.isRunning) return;
            this.isRunning = true;
            this.deadline = Date.now() + this.timeRemaining * 1000;
            this.saveState();
            this.intervalId = setInterval(() => this.tick(), 1000);
            this.render();
            this.attachEventListeners();
        }

        pauseTimer() {
            this.isRunning = false;
            if (this.deadline) this.timeRemaining = Math.max(0, Math.ceil((this.deadline - Date.now()) / 1000));
            this.deadline = 0;
            this.saveState();
            if (this.intervalId) {
                clearInterval(this.intervalId);
                this.intervalId = null;
            }
            this.render();
            this.attachEventListeners();
        }

        resetTimer() {
            this.pauseTimer();
            this.timeRemaining = (this.isBreak ? this.getBreakDuration() : this.workMinutes) * 60;
            this.saveState();
            this.render();
            this.attachEventListeners();
        }

        skipPhase() {
            this.pauseTimer();
            if (!this.isBreak) {
                // Skipping focus -> go to break (counts as completed session)
                this.completedSessions++;
                this.saveState();
            }
            this.switchPhase();
        }

        tick() {
            this.timeRemaining = Math.max(0, Math.ceil((this.deadline - Date.now()) / 1000));

            if (this.timeRemaining <= 0) {
                this.completePhase();
            } else {
                // Update display without full re-render for performance
                const timeEl = this.container.querySelector('.widget-pomodoro-time');
                if (timeEl) {
                    const minutes = Math.floor(this.timeRemaining / 60);
                    const seconds = this.timeRemaining % 60;
                    timeEl.textContent = `${minutes.toString().padStart(2, '0')}:${seconds.toString().padStart(2, '0')}`;
                }
            }
        }

        completePhase() {
            this.pauseTimer();

            if (!this.isBreak) {
                // Completed a focus session
                this.completedSessions++;
                this.saveState();
                this.notifyUser('Focus session complete! Time for a break.');
            } else {
                this.notifyUser('Break over! Ready to focus?');
            }

            this.switchPhase();
        }

        switchPhase() {
            this.isBreak = !this.isBreak;
            this.timeRemaining = (this.isBreak ? this.getBreakDuration() : this.workMinutes) * 60;
            this.saveState();
            this.render();
            this.attachEventListeners();
        }

        getBreakDuration() {
            // Long break every N sessions
            if (this.completedSessions > 0 && this.completedSessions % this.sessionsUntilLongBreak === 0) {
                return this.longBreakMinutes;
            }
            return this.breakMinutes;
        }

        notifyUser(message) {
            // Try browser notification
            if ('Notification' in window && Notification.permission === 'granted') {
                new Notification('Pomodoro Timer', { body: message, icon: '🍅' });
            }
        }

        saveState() {
            Object.assign(this.instance.settings, {
                completedSessions: this.completedSessions, isBreak: this.isBreak,
                timeRemaining: this.timeRemaining, deadline: this.deadline
            });
            this.saveToDashboard();
        }

        async unmount() {
            if (this.intervalId) {
                clearInterval(this.intervalId);
                this.intervalId = null;
            }
            await super.unmount();
        }
    }
    class DashboardState {
        constructor() {
            this.scope = null;
            this.widgets = [];
            this.mountedWidgets = new Map();
            this.revision = 0;
            this.generation = 0;
            this.loaded = false;
            this.dirty = false;
            this.saving = false;
            this.blocked = false;
        }

        get visibleWidgets() {
            return this.widgets.filter(widget => widgetRegistry.get(widget.widgetId));
        }

        get endpoint() {
            return '/api/mycelia/' + encodeURIComponent(this.scope) + '/widget-layout';
        }

        async load(generation) {
            try {
                const response = await fetch(this.endpoint, { cache: 'no-store' });
                if (!response.ok) throw new Error();
                const result = await response.json();
                if (generation !== this.generation) return;
                this.widgets = result.layout.widgets;
                this.revision = result.revision;
                this.loaded = true;
                this.migrateIfNeeded();
                const warmth = this.visibleWidgets.find(widget => widget.widgetId === 'widget-warmth');
                applyWarmth(safeNumber(warmth?.settings?.value, 0, -100, 100));
            } catch {
                if (generation === this.generation) setStatus('The widget layout could not load.');
            }
        }

        save() {
            if (!this.loaded) return;
            updateCanvasSize();
            this.dirty = true;
            if (!this.blocked) void this.flush();
        }

        async flush() {
            if (this.saving || !this.loaded || this.blocked) return;
            this.saving = true;
            const generation = this.generation;
            try {
                while (this.dirty && generation === this.generation) {
                    this.dirty = false;
                    const response = await fetch(this.endpoint, {
                        method: 'PUT', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ layout: { version: 2, widgets: this.widgets }, revision: this.revision }),
                    });
                    if (!response.ok) {
                        if (response.status === 409) {
                            this.blocked = true;
                            setStatus('The layout changed in another tab. Reload to load the saved layout.');
                            return;
                        }
                        throw new Error();
                    }
                    const result = await response.json();
                    if (generation === this.generation) {
                        this.revision = result.revision;
                        setStatus('');
                    }
                }
            } catch {
                if (generation === this.generation) {
                    this.dirty = true;
                    setStatus('The widget layout could not be saved.', true);
                }
            } finally {
                this.saving = false;
                if (generation !== this.generation && this.dirty && !this.blocked) void this.flush();
            }
        }

        // Migrate from old grid-based format to new freeform format
        migrateIfNeeded() {
            let needsSave = false;
            const WIDGET_GAP = 20;
            const PADDING = 20;

            this.widgets.forEach((widget, index) => {
                // Check if this is old format (has 'position' field instead of x/y)
                if (widget.position !== undefined && widget.x === undefined) {
                    needsSave = true;

                    // Get dimensions from old format
                    const manifest = widgetRegistry.get(widget.widgetId);
                    const sizeClass = widget.size || (manifest?.size?.default) || 'small';
                    const defaultDims = widgetRegistry.getDefaultDimensions(sizeClass);

                    // Use custom size if set, otherwise default
                    widget.width = safeNumber(widget.settings?._customWidth, defaultDims.width, 200, 200000);
                    widget.height = safeNumber(widget.settings?._customHeight, defaultDims.height, 150, 200000);

                    // Clean up old settings
                    if (widget.settings) {
                        delete widget.settings._customWidth;
                        delete widget.settings._customHeight;
                    }

                    // Calculate position based on old position index
                    // Layout in rows, 3 widgets per row
                    const widgetsPerRow = 3;
                    const row = Math.floor(index / widgetsPerRow);
                    const col = index % widgetsPerRow;
                    const avgWidth = 300;

                    widget.x = PADDING + col * (avgWidth + WIDGET_GAP);
                    widget.y = PADDING + row * (250 + WIDGET_GAP);

                    // Remove old fields
                    delete widget.position;
                    delete widget.size;
                }
            });

            if (needsSave) {
                this.save();
            }
        }

        saveWidget(instance) {
            const index = this.widgets.findIndex(w => w.instanceId === instance.instanceId);
            if (index >= 0 && this.widgets[index] === instance) this.save();
        }

        addWidget(instance) {
            // Find a non-overlapping position for the new widget
            const position = this.findNonOverlappingPosition(instance.width, instance.height);
            instance.x = position.x;
            instance.y = position.y;
            this.widgets.push(instance);
            this.save();
        }

        removeWidget(instanceId) {
            this.widgets = this.widgets.filter(w => w.instanceId !== instanceId);
            this.save();
        }

        // Find first non-overlapping position for a new widget
        findNonOverlappingPosition(width, height) {
            const PADDING = 20;
            const GAP = 20;
            const grid = document.getElementById('widget-dashboard-grid');
            const containerWidth = grid ? grid.clientWidth : 800;

            // Try positions in a grid pattern
            for (let y = PADDING; y < 2000; y += height + GAP) {
                for (let x = PADDING; x <= containerWidth - width - PADDING; x += 50) {
                    const testRect = { x, y, width, height };
                    let overlaps = false;

                    for (const widget of this.visibleWidgets) {
                        if (checkCollision(testRect, widget)) {
                            overlaps = true;
                            break;
                        }
                    }

                    if (!overlaps) {
                        return { x, y };
                    }
                }
            }

            // Fallback: place below all existing widgets
            let maxY = PADDING;
            for (const widget of this.visibleWidgets) {
                maxY = Math.max(maxY, widget.y + widget.height + GAP);
            }
            return { x: PADDING, y: maxY };
        }
    }

    function checkCollision(rectA, rectB) {
        return !(
            rectA.x + rectA.width <= rectB.x ||
            rectA.x >= rectB.x + rectB.width ||
            rectA.y + rectA.height <= rectB.y ||
            rectA.y >= rectB.y + rectB.height
        );
    }

    function getContainerBounds() {
        const grid = document.getElementById('widget-dashboard-grid');
        if (!grid) return { width: 800, height: 600 };
        return {
            width: grid.clientWidth,
            height: Math.max(grid.clientHeight, grid.scrollHeight, 2000) // Allow scrolling
        };
    }

    // Calculate the minimum push distance to resolve a collision
    function calculatePushVector(dragged, target) {
        // Calculate overlap on each axis
        const overlapLeft = (dragged.x + dragged.width) - target.x;
        const overlapRight = (target.x + target.width) - dragged.x;
        const overlapTop = (dragged.y + dragged.height) - target.y;
        const overlapBottom = (target.y + target.height) - dragged.y;

        // Find the minimum push direction
        const minX = overlapLeft < overlapRight ? -overlapLeft : overlapRight;
        const minY = overlapTop < overlapBottom ? -overlapTop : overlapBottom;

        // Push in the direction with smallest overlap
        if (Math.abs(minX) < Math.abs(minY)) {
            return { x: minX, y: 0 };
        } else {
            return { x: 0, y: minY };
        }
    }

    // Try to push a widget and return the new positions if successful
    function tryPushWidgets(draggedInstance, allWidgets, depth = 0) {
        if (depth > 5) return null; // Prevent infinite recursion

        const PADDING = 20;
        const bounds = getContainerBounds();
        const pushResults = new Map(); // instanceId -> new position

        // Find all widgets that collide with the dragged widget
        const collidingWidgets = allWidgets.filter(w =>
            w.instanceId !== draggedInstance.instanceId &&
            checkCollision(draggedInstance, w)
        );

        if (collidingWidgets.length === 0) {
            return pushResults; // No collisions, success
        }

        for (const target of collidingWidgets) {
            const pushVector = calculatePushVector(draggedInstance, target);
            const newX = target.x + pushVector.x;
            const newY = target.y + pushVector.y;

            // Check bounds
            if (newX < PADDING || newY < PADDING ||
                newX + target.width > bounds.width - PADDING) {
                return null; // Can't push, would go out of bounds
            }

            // Create a test rect for the pushed widget
            const pushedRect = {
                ...target,
                x: newX,
                y: newY,
                instanceId: target.instanceId
            };

            // Check if this push causes new collisions (excluding the dragged widget)
            const wouldCollide = allWidgets.some(w =>
                w.instanceId !== draggedInstance.instanceId &&
                w.instanceId !== target.instanceId &&
                checkCollision(pushedRect, w)
            );

            if (wouldCollide) {
                // Try recursive push
                const recursiveResult = tryPushWidgets(
                    pushedRect,
                    allWidgets.filter(w => w.instanceId !== target.instanceId),
                    depth + 1
                );
                if (recursiveResult === null) {
                    return null; // Can't push cascade
                }
                // Merge recursive results
                for (const [id, pos] of recursiveResult) {
                    pushResults.set(id, pos);
                }
            }

            pushResults.set(target.instanceId, { x: newX, y: newY });
        }

        return pushResults;
    }

    const widgetRegistry = new WidgetRegistry();
    const dashboardState = new DashboardState();
    let closeFocused = null;

    function registerBuiltInWidgets() {
        // Quick Notes
        widgetRegistry.register({
            id: 'widget-quick-notes',
            name: 'Quick Notes',
            description: 'Jot down quick thoughts',
            icon: '📝',
            author: 'Control Room',
            version: '1.0.0',
            size: {
                default: 'small',
                allowedSizes: ['small', 'medium', 'large']
            },
            configurable: true,
            settings: {
                showPreview: {
                    type: 'checkbox',
                    label: 'Show Markdown Preview',
                    default: false
                },
                content: {
                    type: 'text',
                    label: 'Content',
                    default: ''
                },
                lastModified: {
                    type: 'number',
                    label: 'Last Modified',
                    default: 0
                }
            }
        }, QuickNotesWidget);

        // Warmth
        widgetRegistry.register({
            id: 'widget-warmth',
            name: 'Warmth',
            description: 'Adjust color temperature',
            icon: '🎨',
            author: 'Control Room',
            version: '1.0.0',
            size: {
                default: 'small',
                allowedSizes: ['small']
            },
            configurable: false,
            settings: {}
        }, WarmthWidget);

        // Ambient Sound
        widgetRegistry.register({
            id: 'widget-ambient-sound',
            name: 'Ambient Sound',
            description: 'Background soundscapes for focus',
            icon: '🎵',
            author: 'Control Room',
            version: '1.0.0',
            size: {
                default: 'small',
                allowedSizes: ['small', 'medium']
            },
            configurable: false,
            settings: {
                volume: {
                    type: 'number',
                    label: 'Volume',
                    default: 0.5
                },
                activeSounds: {
                    type: 'array',
                    label: 'Active Sounds',
                    default: []
                }
            }
        }, AmbientSoundWidget);

        // Pomodoro Timer
        widgetRegistry.register({
            id: 'widget-pomodoro',
            name: 'Pomodoro Timer',
            description: 'Focus timer with work/break cycles',
            icon: '🍅',
            author: 'Control Room',
            version: '1.0.0',
            size: {
                default: 'small',
                allowedSizes: ['small']
            },
            configurable: false,
            settings: {
                workMinutes: {
                    type: 'number',
                    label: 'Work Duration (min)',
                    default: 25
                },
                breakMinutes: {
                    type: 'number',
                    label: 'Break Duration (min)',
                    default: 5
                },
                longBreakMinutes: {
                    type: 'number',
                    label: 'Long Break (min)',
                    default: 15
                },
                sessionsUntilLongBreak: {
                    type: 'number',
                    label: 'Sessions Until Long Break',
                    default: 4
                },
                completedSessions: {
                    type: 'number',
                    label: 'Completed Sessions',
                    default: 0
                }
            }
        }, PomodoroWidget);

    }
    function setStatus(message, retry = false) {
        const status = element('widget-layout-status');
        if (!status) return;
        status.replaceChildren(message);
        if (retry) {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = 'Retry save';
            button.addEventListener('click', () => dashboardState.flush());
            status.append(' ', button);
        }
    }

    function updateCanvasSize() {
        const grid = element('widget-dashboard-grid');
        if (!grid) return;
        const visible = dashboardState.visibleWidgets;
        const bottom = visible.reduce((height, widget) => Math.max(height, widget.y + widget.height + 20), 0);
        grid.style.minHeight = bottom ? `${bottom}px` : '';
    }

    async function setWidgetMind(mind) {
        const container = element('workbench-widgets');
        const scope = mind?.identity && !mind.readOnly ? mind.id : null;
        if (!container || scope === dashboardState.scope) return;
        closeFocused?.();
        for (const widget of dashboardState.mountedWidgets.values()) void widget.unmount();
        dashboardState.mountedWidgets.clear();
        Object.assign(dashboardState, {
            scope, widgets: [], loaded: false, dirty: false, blocked: false, revision: 0,
        });
        const generation = ++dashboardState.generation;
        container.replaceChildren();
        if (!scope) return;

        container.innerHTML = `
            <div class="widget-dashboard-toolbar">
                <button type="button" id="btn-add-first-widget" disabled>Add widget</button>
                <p id="widget-layout-status" role="status">Loading widgets…</p>
            </div>
            <div class="workbench-dashboard" id="widget-dashboard-grid" aria-label="Widget canvas"></div>
        `;
        element('btn-add-first-widget').addEventListener('click', showWidgetPicker);
        await dashboardState.load(generation);
        if (generation !== dashboardState.generation || !dashboardState.loaded) return;
        element('btn-add-first-widget').disabled = false;
        setStatus('');
        for (const instance of dashboardState.visibleWidgets) renderWidgetCard(element('widget-dashboard-grid'), instance);
        updateCanvasSize();
        if (dashboardState.widgets.length > dashboardState.visibleWidgets.length) {
            setStatus('Some saved widgets are unavailable in this version. Their settings are kept.');
        }
    }

    function showWidgetFocusModal(instanceId) {
        const widget = dashboardState.mountedWidgets.get(instanceId);
        if (!widget || widget.manifest.focusable === false || closeFocused) return;
        const dialog = document.createElement('dialog');
        dialog.className = 'widget-dialog widget-focus-modal';
        dialog.setAttribute('aria-label', widget.manifest.name);
        dialog.innerHTML = `
            <div class="widget-focus-header">
                <div class="widget-focus-title">
                    <span class="widget-icon">${escapeHtml(widget.manifest.icon || '')}</span>
                    <span class="widget-name">${escapeHtml(widget.manifest.name)}</span>
                </div>
                <button class="widget-focus-close-btn" type="button" aria-label="Close">×</button>
            </div>
            <div class="widget-focus-body"></div>`;
        document.body.append(dialog);
        closeFocused = () => dialog.close();
        dialog.addEventListener('close', () => {
            widget.detachEventListeners();
            widget.exitFocusMode();
            void Promise.resolve(widget.render()).then(() => widget.attachEventListeners());
            closeFocused = null;
            dialog.remove();
        }, { once: true });
        dialog.querySelector('button').addEventListener('click', closeFocused);
        dialog.showModal();
        void widget.renderFocused(dialog.querySelector('.widget-focus-body'));
    }

    function removeWidgetCard(instanceId) {
        const card = document.querySelector(`[data-instance-id="${instanceId}"]`);
        if (!card) return;
        const widget = dashboardState.mountedWidgets.get(instanceId);
        if (widget) {
            void widget.unmount();
            dashboardState.mountedWidgets.delete(instanceId);
        }
        dashboardState.removeWidget(instanceId);
        if (widget?.manifest.id === 'widget-warmth') {
            const warmth = dashboardState.visibleWidgets.find(item => item.widgetId === 'widget-warmth');
            applyWarmth(safeNumber(warmth?.settings?.value, 0, -100, 100));
        }
        card.classList.add('widget-unmounting');
        setTimeout(() => card.remove(), 300);
    }

    function showWidgetPicker() {
        if (!dashboardState.loaded || document.querySelector('.widget-picker-modal[open]')) return;
        const dialog = document.createElement('dialog');
        dialog.className = 'widget-dialog widget-picker-modal';
        dialog.setAttribute('aria-labelledby', 'widget-picker-title');
        dialog.innerHTML = `
            <div class="widget-focus-header">
                <h2 id="widget-picker-title">Add widget</h2>
                <button type="button" aria-label="Close picker">Close</button>
            </div>
            <div class="widget-picker">
                <div class="widget-picker-grid">
                    ${widgetRegistry.list().map(manifest => `
                        <div class="widget-picker-card" data-widget-id="${manifest.id}">
                            <div class="widget-picker-icon">${escapeHtml(manifest.icon || '')}</div>
                            <div class="widget-picker-name">${escapeHtml(manifest.name)}</div>
                            <div class="widget-picker-description">${escapeHtml(manifest.description || '')}</div>
                            <button class="btn-primary widget-picker-add-btn" type="button"
                                    aria-label="Add ${escapeHtml(manifest.name)}">Add</button>
                        </div>
                    `).join('')}
                </div>
            </div>`;
        for (const button of dialog.querySelectorAll('.widget-picker-add-btn')) {
            button.addEventListener('click', () => {
                addWidgetToGrid(button.closest('[data-widget-id]').dataset.widgetId);
                dialog.close();
            });
        }
        dialog.querySelector('.widget-focus-header button').addEventListener('click', () => dialog.close());
        dialog.addEventListener('close', () => dialog.remove(), { once: true });
        document.body.append(dialog);
        dialog.showModal();
    }

    function addWidgetToGrid(widgetId) {
        const grid = element('widget-dashboard-grid');
        if (!grid || !dashboardState.loaded) return;
        const instance = widgetRegistry.createInstance(widgetId);
        dashboardState.addWidget(instance);
        renderWidgetCard(grid, instance);
        updateCanvasSize();
    }

    function renderWidgetCard(grid, instance) {
        const manifest = widgetRegistry.get(instance.widgetId);
        if (!manifest) return;

        // Create widget wrapper
        const card = document.createElement('div');
        card.className = 'workbench-card widget-card';
        card.dataset.instanceId = instance.instanceId;

        // Apply absolute positioning
        card.style.left = instance.x + 'px';
        card.style.top = instance.y + 'px';
        card.style.width = instance.width + 'px';
        card.style.height = instance.height + 'px';

        // Widget header
        const header = document.createElement('div');
        header.className = 'widget-header';
        header.innerHTML = `
            <div class="widget-title">
                <span class="widget-icon">${escapeHtml(manifest.icon || '')}</span>
                <span class="widget-name">${escapeHtml(manifest.name)}</span>
            </div>
            <div class="widget-controls">
                ${manifest.focusable === false ? '' : '<button class="widget-control-btn widget-focus-btn" type="button" aria-label="Focus widget">⛶</button>'}
                <button class="widget-control-btn widget-remove-btn"  type="button" title="Remove widget" aria-label="Remove widget">×</button>
            </div>
        `;

        // Widget content container
        const content = document.createElement('div');
        content.className = 'widget-body';

        // Resize handle
        const resizeHandle = document.createElement('div');
        resizeHandle.className = 'widget-resize-handle';
        resizeHandle.innerHTML = '⋰';

        card.appendChild(header);
        card.appendChild(content);
        card.appendChild(resizeHandle);
        grid.appendChild(card);

        // Mount animation
        requestAnimationFrame(() => {
            card.classList.add('widget-mounting');
            setTimeout(() => {
                card.classList.remove('widget-mounting');
                card.classList.add('widget-mounted');
            }, 300);
        });

        Promise.resolve().then(() => {
            const widget = new manifest.implementation(instance, manifest);
            dashboardState.mountedWidgets.set(instance.instanceId, widget);
            return widget.mount(content);
        }).catch(() => {
            content.textContent = 'This widget could not open.';
        });

        // Wire remove button
        const removeBtn = header.querySelector('.widget-remove-btn');
        if (removeBtn) {
            removeBtn.addEventListener('click', () => {
                if (confirm(`Remove ${escapeHtml(manifest.name)} widget?`)) {
                    removeWidgetCard(instance.instanceId);
                }
            });
        }

        header.querySelector('.widget-focus-btn')?.addEventListener('click', () => showWidgetFocusModal(instance.instanceId));

        // Wire resize handle
        initWidgetResize(card, resizeHandle, instance);

        // Wire drag-and-drop
        initWidgetDragDrop(card, instance);

        // Wire click-to-focus (cinema mode)
        // Only trigger on click, not on drag or interactive elements
        let clickStartTime = 0;
        let clickStartPos = { x: 0, y: 0 };

        content.addEventListener('mousedown', (e) => {
            // Skip if clicking on interactive elements
            if (e.target.closest('button, a, input, textarea, select, [contenteditable]')) {
                return;
            }
            clickStartTime = Date.now();
            clickStartPos = { x: e.clientX, y: e.clientY };
        });

        content.addEventListener('click', (e) => {
            // Skip if clicking on interactive elements
            if (e.target.closest('button, a, input, textarea, select, [contenteditable]')) {
                return;
            }
            // Only trigger if it was a quick click (not a drag attempt)
            const clickDuration = Date.now() - clickStartTime;
            const clickDistance = Math.sqrt(
                Math.pow(e.clientX - clickStartPos.x, 2) +
                Math.pow(e.clientY - clickStartPos.y, 2)
            );
            // Quick click: less than 300ms and moved less than 5px
            if (clickDuration < 300 && clickDistance < 5) {
                showWidgetFocusModal(instance.instanceId);
            }
        });
    }

    function initWidgetResize(card, handle, instance) {
        let resizeState = null;

        handle.addEventListener('mousedown', (e) => {
            if (e.button !== 0) return;
            e.preventDefault();
            e.stopPropagation();

            resizeState = {
                startX: e.clientX,
                startY: e.clientY,
                startWidth: instance.width,
                startHeight: instance.height
            };

            card.classList.add('widget-resizing');
            document.body.style.cursor = 'nwse-resize';
            document.body.style.userSelect = 'none';

            document.addEventListener('mousemove', handleResizeMove);
            document.addEventListener('mouseup', handleResizeEnd);
        });

        function handleResizeMove(e) {
            if (!resizeState) return;

            const deltaX = e.clientX - resizeState.startX;
            const deltaY = e.clientY - resizeState.startY;

            const newWidth = Math.min(200000, Math.max(200, resizeState.startWidth + deltaX));
            const newHeight = Math.min(200000, Math.max(150, resizeState.startHeight + deltaY));

            // Create test rect to check collisions
            const testRect = {
                ...instance,
                width: newWidth,
                height: newHeight
            };

            // Try to push widgets
            const pushResults = tryPushWidgets(testRect, dashboardState.visibleWidgets);

            // Clear previous push indicators
            document.querySelectorAll('.widget-card').forEach(el => {
                if (el !== card) {
                    el.classList.remove('widget-being-pushed');
                }
            });

            if (pushResults === null) {
                // Can't resize - don't update
                return;
            }

            // Update visual size
            card.style.width = newWidth + 'px';
            card.style.height = newHeight + 'px';

            // Apply pushes visually
            for (const [id, pos] of pushResults) {
                const pushedCard = document.querySelector(`[data-instance-id="${id}"]`);
                if (pushedCard) {
                    pushedCard.classList.add('widget-being-pushed');
                    pushedCard.style.left = pos.x + 'px';
                    pushedCard.style.top = pos.y + 'px';
                }
            }

            // Store pending changes
            resizeState.newWidth = newWidth;
            resizeState.newHeight = newHeight;
            resizeState.pendingPushes = pushResults;
        }

        function handleResizeEnd() {
            if (!resizeState) return;

            document.removeEventListener('mousemove', handleResizeMove);
            document.removeEventListener('mouseup', handleResizeEnd);

            card.classList.remove('widget-resizing');
            document.body.style.cursor = '';
            document.body.style.userSelect = '';

            // Clear push indicators
            document.querySelectorAll('.widget-card').forEach(el => {
                el.classList.remove('widget-being-pushed');
            });

            // Apply changes if valid
            if (resizeState.newWidth !== undefined) {
                instance.width = resizeState.newWidth;
                instance.height = resizeState.newHeight;

                // Apply pushes
                if (resizeState.pendingPushes && resizeState.pendingPushes.size > 0) {
                    for (const [id, pos] of resizeState.pendingPushes) {
                        const pushedWidget = dashboardState.widgets.find(w => w.instanceId === id);
                        if (pushedWidget) {
                            pushedWidget.x = pos.x;
                            pushedWidget.y = pos.y;
                        }
                    }
                }

                dashboardState.save();
            } else {
                // Revert size
                card.style.width = instance.width + 'px';
                card.style.height = instance.height + 'px';

                // Revert pushed widgets
                dashboardState.widgets.forEach(w => {
                    if (w.instanceId !== instance.instanceId) {
                        const widgetCard = document.querySelector(`[data-instance-id="${w.instanceId}"]`);
                        if (widgetCard) {
                            widgetCard.style.left = w.x + 'px';
                            widgetCard.style.top = w.y + 'px';
                        }
                    }
                });
            }

            resizeState = null;
        }
    }

    // ============================================
    // FREEFORM DRAG-AND-DROP SYSTEM
    // ============================================

    let dragState = null; // { card, instance, startX, startY, offsetX, offsetY }

    function initWidgetDragDrop(card, instance) {
        const header = card.querySelector('.widget-header');
        if (!header) return;

        header.addEventListener('mousedown', (e) => {
            // Prevent drag from starting on buttons
            if (e.button !== 0 || e.target.closest('button')) {
                return;
            }

            e.preventDefault();
            startDrag(card, instance, e);
        });
    }

    function startDrag(card, instance, e) {
        const grid = document.getElementById('widget-dashboard-grid');

        dragState = {
            card,
            instance,
            startX: instance.x,
            startY: instance.y,
            pointerX: e.clientX,
            pointerY: e.clientY,
            scrollLeft: grid.scrollLeft,
            scrollTop: grid.scrollTop
        };

        card.classList.add('widget-dragging');
        document.body.style.cursor = 'grabbing';
        document.body.style.userSelect = 'none';

        // Add document-level listeners
        document.addEventListener('mousemove', handleDragMove);
        document.addEventListener('mouseup', handleDragEnd);
    }

    function handleDragMove(e) {
        if (!dragState) return;

        const { card, instance, startX, startY, pointerX, pointerY, scrollLeft, scrollTop } = dragState;
        const grid = document.getElementById('widget-dashboard-grid');
        const PADDING = 20;

        // Calculate new position relative to grid
        let newX = startX + e.clientX - pointerX + grid.scrollLeft - scrollLeft;
        let newY = startY + e.clientY - pointerY + grid.scrollTop - scrollTop;

        // Clamp to bounds (left and top only - allow extending right/bottom)
        newX = Math.min(200000, Math.max(PADDING, newX));
        newY = Math.min(200000, Math.max(PADDING, newY));

        // Update visual position immediately
        card.style.left = newX + 'px';
        card.style.top = newY + 'px';

        // Create a test rect for collision detection
        const testRect = {
            ...instance,
            x: newX,
            y: newY
        };

        // Try to push widgets
        const pushResults = tryPushWidgets(testRect, dashboardState.visibleWidgets);

        // Clear previous push indicators
        document.querySelectorAll('.widget-card').forEach(el => {
            el.classList.remove('widget-being-pushed', 'widget-push-blocked');
        });

        if (pushResults === null) {
            // Push blocked - show visual feedback
            card.classList.add('widget-push-blocked');
        } else {
            card.classList.remove('widget-push-blocked');

            // Apply pushes visually (but don't save yet)
            for (const [id, pos] of pushResults) {
                const pushedCard = document.querySelector(`[data-instance-id="${id}"]`);
                if (pushedCard) {
                    pushedCard.classList.add('widget-being-pushed');
                    pushedCard.style.left = pos.x + 'px';
                    pushedCard.style.top = pos.y + 'px';
                }
            }

            // Store push results for when drag ends
            dragState.pendingPushes = pushResults;
            dragState.newX = newX;
            dragState.newY = newY;
        }
    }

    function handleDragEnd(e) {
        if (!dragState) return;

        const { card, instance, pendingPushes, newX, newY, startX, startY } = dragState;

        // Remove document listeners
        document.removeEventListener('mousemove', handleDragMove);
        document.removeEventListener('mouseup', handleDragEnd);

        // Clear visual states
        card.classList.remove('widget-dragging', 'widget-push-blocked');
        document.body.style.cursor = '';
        document.body.style.userSelect = '';

        document.querySelectorAll('.widget-card').forEach(el => {
            el.classList.remove('widget-being-pushed');
        });

        // Check if we have a valid drop position
        if (pendingPushes !== undefined && newX !== undefined) {
            // Update dragged widget position
            instance.x = newX;
            instance.y = newY;

            // Apply all pushes to the data model
            if (pendingPushes && pendingPushes.size > 0) {
                for (const [id, pos] of pendingPushes) {
                    const pushedWidget = dashboardState.widgets.find(w => w.instanceId === id);
                    if (pushedWidget) {
                        pushedWidget.x = pos.x;
                        pushedWidget.y = pos.y;
                    }
                }
            }

            // Save all changes
            dashboardState.save();
        } else {
            // Revert to original position
            card.style.left = startX + 'px';
            card.style.top = startY + 'px';

            // Revert any pushed widgets
            dashboardState.widgets.forEach(w => {
                const widgetCard = document.querySelector(`[data-instance-id="${w.instanceId}"]`);
                if (widgetCard && w.instanceId !== instance.instanceId) {
                    widgetCard.style.left = w.x + 'px';
                    widgetCard.style.top = w.y + 'px';
                }
            });
        }

        dragState = null;
    }

    function hslToHex(h, s, l) {
        s /= 100;
        l /= 100;
        const a = s * Math.min(l, 1 - l);
        const f = n => {
            const k = (n + h / 30) % 12;
            const color = l - a * Math.max(Math.min(k - 3, 9 - k, 1), -1);
            return Math.round(255 * color).toString(16).padStart(2, '0');
        };
        return `#${f(0)}${f(8)}${f(4)}`;
    }

    function hslToRgb(h, s, l) {
        s /= 100;
        l /= 100;
        const a = s * Math.min(l, 1 - l);
        const f = n => {
            const k = (n + h / 30) % 12;
            return Math.round(255 * (l - a * Math.max(Math.min(k - 3, 9 - k, 1), -1)));
        };
        return { r: f(0), g: f(8), b: f(4) };
    }

    function applyWarmth(value) {
        const BASE_HUE = 207;
        const hueShift = value * 0.5;
        const hue = BASE_HUE + hueShift;

        // Calculate warmth color for card backgrounds and border accents
        const warmthColor = hslToHex(hue, 70, 45);
        const warmthColorDark = hslToHex(hue, 70, 35);

        const rgb = hslToRgb(hue, 70, 45);

        // Card background tints - more visible opacity for actual background tinting
        const cardTint = `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.08)`;
        const cardTintHover = `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.14)`;
        const cardTintStrong = `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.18)`;

        // Border/edge accent colors - for card borders on hover/active states
        const warmthGlow = `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.25)`;
        const warmthGlowStrong = `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.4)`;

        const root = element('workbench-widgets');
        if (!root) return;
        // Card tinting
        root.style.setProperty('--card-tint', cardTint);
        root.style.setProperty('--card-tint-hover', cardTintHover);
        root.style.setProperty('--card-tint-strong', cardTintStrong);
        // Border/edge accents for warmth-responsive elements
        root.style.setProperty('--warmth-border', warmthColor);
        root.style.setProperty('--warmth-border-dark', warmthColorDark);
        root.style.setProperty('--warmth-glow', warmthGlow);
        root.style.setProperty('--warmth-glow-strong', warmthGlowStrong);
    }
    window.widgetRegistry = widgetRegistry;
    window.dashboardState = dashboardState;
    window.Widget = Widget;
    window.applyWarmth = applyWarmth;
    window.setWidgetMind = setWidgetMind;
    window.showWidgetPicker = showWidgetPicker;
    registerBuiltInWidgets();
})();
