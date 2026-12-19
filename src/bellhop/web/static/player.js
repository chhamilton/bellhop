/**
 * Single-tuner live video player overlay controller (`mpegts.js` & `hls.js`).
 */
import { buildPlayerGuideEntries, dialSortTuple, errorMessage, formatChannelNumber, isProgramLive, parseChannelParam, programKey, qualityBadgeClass, resolveSelectedProgramIndex, } from "./guide_logic.js";
import { renderLogoHtml, renderPlayerGuideListHtml, renderProgramDetailInto, restoreFocus, } from "./render.js";
export const MPEGTS_STASH_INITIAL_BYTES = 384 * 1024;
export const MPEGTS_PREROLL_TARGET_SEC = 1.8;
export const MPEGTS_PREROLL_POLL_MS = 150;
export const MPEGTS_PREROLL_TIMEOUT_MS = 3500;
const resetScrollTop = (el) => {
    if (el && "scrollTop" in el) {
        el.scrollTop = 0;
    }
};
export class PlayerGuidePanel {
    deps;
    entries = [];
    nowProgram = null;
    selectedKey = null;
    loadSeq = 0;
    constructor(deps) {
        this.deps = deps;
        this.deps.elList.addEventListener("click", (e) => {
            const ch = this.deps.getActiveChannel();
            if (!ch)
                return;
            const target = e.target;
            const item = target
                ? typeof target.closest === "function"
                    ? target.closest("[data-guide-idx]")
                    : target.dataset["guideIdx"] !== undefined
                        ? target
                        : null
                : null;
            if (!item)
                return;
            const rawIdx = item.dataset["guideIdx"];
            if (rawIdx === undefined)
                return;
            const idx = Number(rawIdx);
            if (Number.isInteger(idx)) {
                this.selectIndex(ch, idx);
            }
        });
    }
    reset() {
        this.loadSeq += 1;
        this.entries = [];
        this.nowProgram = null;
        this.selectedKey = null;
        resetScrollTop(this.deps.elTitle.parentElement);
        resetScrollTop(this.deps.elList.parentElement);
    }
    async loadForChannel(ch) {
        const mySeq = ++this.loadSeq;
        this.renderState(ch, ch.schedule || []);
        try {
            const channelKey = ch.channel_id || String(ch.chno);
            const resp = await fetch(this.deps.withLineupQuery(`/api/epg/${encodeURIComponent(channelKey)}`));
            if (!resp.ok || mySeq !== this.loadSeq)
                return;
            const data = (await resp.json());
            if (mySeq !== this.loadSeq)
                return;
            const active = this.deps.getActiveChannel();
            const activeKey = active ? active.channel_id || String(active.chno) : "";
            if (active && activeKey === channelKey && Array.isArray(data.programs)) {
                this.renderState(active, data.programs);
            }
        }
        catch {
            // Keep locally cached schedule if EPG detail fetch fails.
        }
    }
    tick(ch, nowSec = Math.floor(Date.now() / 1000)) {
        const selectedIdx = resolveSelectedProgramIndex(this.entries, this.selectedKey, this.nowProgram);
        if (selectedIdx === -1) {
            this.selectedKey = null;
        }
        const selectedProg = selectedIdx >= 0
            ? (this.entries[selectedIdx] ?? null)
            : this.nowProgram;
        renderProgramDetailInto({
            elTitle: this.deps.elTitle,
            elBody: this.deps.elBody,
            channel: ch,
            program: selectedProg,
            timezone: this.deps.getTimezone(),
            nowSec,
        });
    }
    selectIndex(ch, idx, nowSec = Math.floor(Date.now() / 1000)) {
        if (!Number.isInteger(idx) || idx < 0 || idx >= this.entries.length) {
            return;
        }
        const chosen = this.entries[idx];
        if (!chosen)
            return;
        const isNowEntry = this.nowProgram !== null &&
            programKey(chosen) === programKey(this.nowProgram);
        this.selectedKey = isNowEntry ? null : programKey(chosen);
        renderProgramDetailInto({
            elTitle: this.deps.elTitle,
            elBody: this.deps.elBody,
            channel: ch,
            program: chosen,
            timezone: this.deps.getTimezone(),
            nowSec,
        });
        resetScrollTop(this.deps.elTitle.parentElement);
        if (!this.syncListSelectionInPlace(idx)) {
            this.deps.elList.innerHTML = renderPlayerGuideListHtml({
                entries: this.entries,
                nowProgram: this.nowProgram,
                selectedIndex: idx,
                timezone: this.deps.getTimezone(),
                nowSec,
            });
        }
    }
    renderState(ch, programs, nowSec = Math.floor(Date.now() / 1000)) {
        const nowProg = programs.find((p) => isProgramLive(p, nowSec)) || ch.now_playing || null;
        this.nowProgram = nowProg;
        this.entries = buildPlayerGuideEntries(programs, nowProg, nowSec);
        const selectedIdx = resolveSelectedProgramIndex(this.entries, this.selectedKey, nowProg);
        if (selectedIdx === -1) {
            this.selectedKey = null;
        }
        const selectedProg = selectedIdx >= 0 ? (this.entries[selectedIdx] ?? null) : nowProg;
        renderProgramDetailInto({
            elTitle: this.deps.elTitle,
            elBody: this.deps.elBody,
            channel: ch,
            program: selectedProg,
            timezone: this.deps.getTimezone(),
            nowSec,
        });
        this.deps.elList.innerHTML = renderPlayerGuideListHtml({
            entries: this.entries,
            nowProgram: nowProg,
            selectedIndex: selectedIdx,
            timezone: this.deps.getTimezone(),
            nowSec,
        });
    }
    syncListSelectionInPlace(selectedIdx) {
        if (typeof this.deps.elList.querySelectorAll !== "function") {
            return false;
        }
        const items = Array.from(this.deps.elList.querySelectorAll("[data-guide-idx]"));
        if (items.length === 0) {
            return false;
        }
        for (const item of items) {
            const isSelected = Number(item.dataset["guideIdx"]) === selectedIdx;
            item.classList.toggle("is-selected", isSelected);
            item.setAttribute("aria-pressed", isSelected ? "true" : "false");
        }
        return true;
    }
}
export const getBufferedRunwaySec = (video) => {
    const buffered = video.buffered;
    if (!buffered || buffered.length === 0)
        return 0;
    const ct = Number.isFinite(video.currentTime) ? video.currentTime : 0;
    for (let i = 0; i < buffered.length; i += 1) {
        const start = buffered.start(i);
        const end = buffered.end(i);
        if (ct >= start && ct <= end) {
            return Math.max(0, end - ct);
        }
        if (ct < start) {
            return Math.max(0, end - start);
        }
    }
    return 0;
};
export const createPlayerController = (deps) => {
    const { pageClientId, state, elOverlay, elBackdrop, elPlayerStage, elVideo, elUnmuteBtn, elClickPlayBox, elClickPlayBtn, elSpinner, elStatusText, elErrorBox, elErrorText, elPlayerLogoWrap, elPlayerChno, elPlayerName, elPlayerQuality, elPlayerLivePill, elPlayerCategory, elPlayerNowTitle, elPlayerProgramBody, elPlayerUpcomingList, elSettingsOverlay, requireEl, syncUrlFromState, syncModeButtons, withLineupQuery = (basePath) => basePath, onChannelTakenOffline, } = deps;
    const elCloseOfflineBtn = typeof document.getElementById === "function"
        ? document.getElementById("close-offline-btn")
        : null;
    const elRetryBtn = requireEl("retry-stream-btn");
    const elSwitchModeBtn = requireEl("switch-mode-btn");
    const elFullscreenBtn = requireEl("fullscreen-btn");
    const elPipBtn = requireEl("pip-btn");
    const modeButtons = Array.from(document.querySelectorAll("[data-mode]"));
    let mpegtsPlayer = null;
    let hlsPlayer = null;
    let autoMuted = false;
    let activeChannelOffline = false;
    let lastFocusedBeforePlayer = null;
    let tuneSeq = 0;
    let overlaySeq = 0;
    let preRollPending = false;
    let hasStartedPlaying = false;
    let preRollPollTimer = null;
    let preRollTimeoutTimer = null;
    let activePreRollCheck = null;
    const guidePanel = new PlayerGuidePanel({
        elTitle: elPlayerNowTitle,
        elBody: elPlayerProgramBody,
        elList: elPlayerUpcomingList,
        getTimezone: () => state.timezone,
        getActiveChannel: () => state.activeChannel,
        withLineupQuery,
    });
    const clearPreRollTimers = () => {
        if (preRollPollTimer !== null) {
            globalThis.clearInterval(preRollPollTimer);
            preRollPollTimer = null;
        }
        if (preRollTimeoutTimer !== null) {
            globalThis.clearTimeout(preRollTimeoutTimer);
            preRollTimeoutTimer = null;
        }
        activePreRollCheck = null;
        preRollPending = false;
    };
    const destroyActivePlayers = (notifyServerRelease = false) => {
        clearPreRollTimers();
        tuneSeq += 1;
        hasStartedPlaying = false;
        if (mpegtsPlayer) {
            const prevMpegts = mpegtsPlayer;
            mpegtsPlayer = null;
            try {
                prevMpegts.pause();
                prevMpegts.unload();
                prevMpegts.detachMediaElement();
                prevMpegts.destroy();
            }
            catch {
                // Ignore media teardown errors on rapid channel switches.
            }
        }
        if (hlsPlayer) {
            const prevHls = hlsPlayer;
            hlsPlayer = null;
            try {
                prevHls.destroy();
            }
            catch {
                // Ignore HLS teardown errors.
            }
        }
        try {
            elVideo.pause();
            elVideo.removeAttribute("src");
            elVideo.load();
        }
        catch {
            // Ignore video reset errors.
        }
        if (notifyServerRelease) {
            fetch(`/api/tuner/release?client=${encodeURIComponent(pageClientId)}`, {
                method: "POST",
                keepalive: true,
            }).catch(() => { });
        }
        elUnmuteBtn.hidden = true;
        elClickPlayBox.hidden = true;
    };
    const isFullscreenActive = () => {
        const webkitDoc = document;
        return Boolean(document.fullscreenElement ||
            webkitDoc.webkitFullscreenElement ||
            elVideo.webkitDisplayingFullscreen);
    };
    const exitActiveFullscreen = async () => {
        const webkitDoc = document;
        try {
            if (document.fullscreenElement &&
                typeof document.exitFullscreen === "function") {
                await document.exitFullscreen();
            }
            else if (webkitDoc.webkitFullscreenElement &&
                typeof webkitDoc.webkitExitFullscreen === "function") {
                await webkitDoc.webkitExitFullscreen();
            }
            else if (elVideo.webkitDisplayingFullscreen &&
                typeof elVideo.webkitExitFullscreen === "function") {
                elVideo.webkitExitFullscreen();
            }
        }
        catch {
            // Ignore fullscreen exit errors.
        }
    };
    const setOfflineControlsDisabled = (disabled) => {
        for (const btn of modeButtons) {
            btn.disabled = disabled;
        }
        elFullscreenBtn.disabled = disabled;
        elPipBtn.disabled = disabled;
    };
    const formatUpstream502Error = (altMode) => `Stream temporarily unavailable (upstream error). Click Retry to try remaining backups or switch to ${altMode}.`;
    const handleStreamGone = () => {
        const offlineCh = state.activeChannel;
        markActiveChannelOffline();
        if (offlineCh) {
            onChannelTakenOffline?.(offlineCh);
        }
    };
    const setPlayerStatus = (status, message = "") => {
        if (status === "error" && activeChannelOffline) {
            return;
        }
        const isOffline = status === "offline";
        elPlayerLivePill.classList.remove("is-live", "is-error");
        activeChannelOffline = isOffline;
        setOfflineControlsDisabled(isOffline);
        elRetryBtn.hidden = isOffline;
        elSwitchModeBtn.hidden = isOffline;
        if (elCloseOfflineBtn)
            elCloseOfflineBtn.hidden = !isOffline;
        if (status === "connecting") {
            elPlayerLivePill.textContent = "TUNING…";
            elStatusText.textContent = message || "Connecting to live stream…";
            elSpinner.hidden = false;
            elErrorBox.hidden = true;
            elClickPlayBox.hidden = true;
        }
        else if (status === "live") {
            elPlayerLivePill.textContent = `LIVE • ${state.streamMode === "mpegts" ? "TS" : "HLS"}`;
            elPlayerLivePill.classList.add("is-live");
            elSpinner.hidden = true;
            elErrorBox.hidden = true;
            elClickPlayBox.hidden = true;
        }
        else if (isOffline) {
            elPlayerLivePill.textContent = "OFFLINE";
            elPlayerLivePill.classList.add("is-error");
            elSpinner.hidden = true;
            elClickPlayBox.hidden = true;
            elUnmuteBtn.hidden = true;
            elErrorText.textContent =
                message ||
                    "This channel is currently offline and has been moved to unavailable channels.";
            elErrorBox.hidden = false;
            if (elCloseOfflineBtn &&
                (!elSettingsOverlay || elSettingsOverlay.hidden)) {
                elCloseOfflineBtn.focus();
            }
            if (isFullscreenActive()) {
                void exitActiveFullscreen();
            }
        }
        else {
            elPlayerLivePill.textContent = "OFFLINE / ERROR";
            elPlayerLivePill.classList.add("is-error");
            elSpinner.hidden = true;
            elClickPlayBox.hidden = true;
            elUnmuteBtn.hidden = true;
            elErrorText.textContent =
                message || "Unable to play stream in current mode.";
            elErrorBox.hidden = false;
            if (isFullscreenActive()) {
                void exitActiveFullscreen();
            }
        }
    };
    const markActiveChannelOffline = (message) => {
        activeChannelOffline = true;
        destroyActivePlayers(true);
        setPlayerStatus("offline", message);
        syncUrlFromState({ replace: true });
    };
    const isActiveChannelOffline = () => activeChannelOffline;
    const refreshActiveOverlayEpg = () => {
        if (!elOverlay.hidden && state.activeChannel) {
            void guidePanel.loadForChannel(state.activeChannel);
        }
    };
    const tickOverlayEpg = (nowSec = Math.floor(Date.now() / 1000)) => {
        if (!elOverlay.hidden && state.activeChannel) {
            guidePanel.tick(state.activeChannel, nowSec);
        }
    };
    const attemptPlayback = async (playFn) => {
        const callTuneSeq = tuneSeq;
        try {
            const p = playFn();
            if (p && typeof p.then === "function") {
                await p;
            }
            if (!state.activeChannel || tuneSeq !== callTuneSeq)
                return;
            elClickPlayBox.hidden = true;
            if (autoMuted && elVideo.muted) {
                elUnmuteBtn.hidden = false;
            }
        }
        catch (err) {
            if (!state.activeChannel || tuneSeq !== callTuneSeq)
                return;
            const errName = err instanceof Error ? err.name : "";
            const errMsg = errorMessage(err);
            const isAutoplayBlocked = errName === "NotAllowedError" ||
                /autoplay|user gesture|didn't interact|not allowed/i.test(errMsg);
            if (!isAutoplayBlocked)
                return;
            if (!elVideo.muted) {
                elVideo.muted = true;
                autoMuted = true;
                try {
                    const p2 = playFn();
                    if (p2 && typeof p2.then === "function") {
                        await p2;
                    }
                    if (!state.activeChannel || tuneSeq !== callTuneSeq)
                        return;
                    elClickPlayBox.hidden = true;
                    elUnmuteBtn.hidden = false;
                    return;
                }
                catch {
                    if (!state.activeChannel || tuneSeq !== callTuneSeq)
                        return;
                }
            }
            elSpinner.hidden = true;
            elClickPlayBox.hidden = false;
        }
    };
    const startPlayback = (ch, { preferMuted = false } = {}) => {
        destroyActivePlayers(false);
        setPlayerStatus("connecting", `Tuning ${formatChannelNumber(ch)} ${ch.name}…`);
        if (preferMuted) {
            elVideo.muted = true;
            autoMuted = true;
            elUnmuteBtn.hidden = false;
        }
        else if (autoMuted) {
            elVideo.muted = false;
            autoMuted = false;
            elUnmuteBtn.hidden = true;
        }
        const cacheBuster = Date.now();
        const clientParam = encodeURIComponent(pageClientId);
        const sep = (url) => (url.includes("?") ? "&" : "?");
        if (state.streamMode === "mpegts") {
            if (window.mpegts && window.mpegts.isSupported()) {
                const absStreamUrl = new URL(`${ch.stream_url}${sep(ch.stream_url)}t=${cacheBuster}&client=${clientParam}`, window.location.origin).href;
                const player = window.mpegts.createPlayer({
                    type: "mpegts",
                    isLive: true,
                    url: absStreamUrl,
                }, {
                    enableWorker: true,
                    enableStashBuffer: true,
                    stashInitialSize: MPEGTS_STASH_INITIAL_BYTES,
                    liveSync: true,
                    liveSyncMaxLatency: 8.0,
                    liveSyncTargetLatency: 4.0,
                    liveSyncPlaybackRate: 1.05,
                    liveBufferLatencyChasing: true,
                    liveBufferLatencyMaxLatency: 25.0,
                    liveBufferLatencyMinRemain: 5.0,
                    autoCleanupSourceBuffer: true,
                    autoCleanupMaxBackwardDuration: 60,
                    autoCleanupMinBackwardDuration: 30,
                });
                mpegtsPlayer = player;
                const myTuneSeq = tuneSeq;
                preRollPending = true;
                const startPreRolledMpegts = () => {
                    if (!preRollPending ||
                        tuneSeq !== myTuneSeq ||
                        mpegtsPlayer !== player) {
                        return;
                    }
                    clearPreRollTimers();
                    try {
                        if (elVideo.buffered &&
                            elVideo.buffered.length > 0 &&
                            elVideo.currentTime < elVideo.buffered.start(0)) {
                            elVideo.currentTime = elVideo.buffered.start(0);
                        }
                    }
                    catch {
                        // Ignore currentTime alignment errors before metadata loads.
                    }
                    void attemptPlayback(() => player.play());
                };
                const checkPreRollReady = () => {
                    if (!preRollPending ||
                        tuneSeq !== myTuneSeq ||
                        mpegtsPlayer !== player) {
                        return;
                    }
                    if (getBufferedRunwaySec(elVideo) >= MPEGTS_PREROLL_TARGET_SEC) {
                        startPreRolledMpegts();
                    }
                };
                activePreRollCheck = checkPreRollReady;
                player.attachMediaElement(elVideo);
                player.on(window.mpegts.Events.ERROR, (_errType, errDetail, errInfo) => {
                    if (mpegtsPlayer !== player)
                        return;
                    clearPreRollTimers();
                    if (errInfo?.code === 410) {
                        handleStreamGone();
                        return;
                    }
                    if (errInfo?.code === 502) {
                        setPlayerStatus("error", formatUpstream502Error("HLS"));
                        return;
                    }
                    setPlayerStatus("error", `MPEG-TS playback error (${errDetail || "stream interrupted"}). Try switching to HLS mode.`);
                });
                player.load();
                checkPreRollReady();
                if (preRollPending && tuneSeq === myTuneSeq && mpegtsPlayer === player) {
                    preRollPollTimer = globalThis.setInterval(checkPreRollReady, MPEGTS_PREROLL_POLL_MS);
                    preRollTimeoutTimer = globalThis.setTimeout(startPreRolledMpegts, MPEGTS_PREROLL_TIMEOUT_MS);
                }
            }
            else {
                state.streamMode = "hls";
                syncModeButtons();
                syncUrlFromState({ replace: true });
                startPlayback(ch, { preferMuted });
            }
        }
        else {
            const hlsUrl = `${ch.hls_url}${sep(ch.hls_url)}t=${cacheBuster}&client=${clientParam}`;
            if (window.Hls && window.Hls.isSupported()) {
                const hls = new window.Hls({
                    lowLatencyMode: false,
                    maxBufferLength: 30,
                    liveBackBufferLength: 30,
                });
                hlsPlayer = hls;
                hls.loadSource(hlsUrl);
                hls.attachMedia(elVideo);
                hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
                    void attemptPlayback(() => elVideo.play());
                });
                hls.on(window.Hls.Events.ERROR, (_ev, data) => {
                    if (hlsPlayer !== hls)
                        return;
                    if (data?.response?.code === 410) {
                        handleStreamGone();
                        return;
                    }
                    if (data && data.fatal) {
                        if (data.response?.code === 502) {
                            setPlayerStatus("error", formatUpstream502Error("MPEG-TS"));
                            return;
                        }
                        setPlayerStatus("error", `HLS error: ${data.details || "manifest/network failure"}. Try MPEG-TS mode.`);
                    }
                });
            }
            else if (elVideo.canPlayType("application/vnd.apple.mpegurl")) {
                elVideo.src = hlsUrl;
                void attemptPlayback(() => elVideo.play());
            }
            else {
                setPlayerStatus("error", "HLS playback is not supported in this browser.");
            }
        }
    };
    elVideo.addEventListener("canplay", () => {
        if (activeChannelOffline)
            return;
        if (preRollPending) {
            activePreRollCheck?.();
            return;
        }
        if (state.activeChannel &&
            !hasStartedPlaying &&
            elVideo.paused &&
            elErrorBox.hidden) {
            void attemptPlayback(() => elVideo.play());
        }
    });
    const onPreRollMediaUpdate = () => {
        if (preRollPending) {
            activePreRollCheck?.();
        }
    };
    elVideo.addEventListener("progress", onPreRollMediaUpdate);
    elVideo.addEventListener("loadeddata", onPreRollMediaUpdate);
    elVideo.addEventListener("playing", () => {
        if (state.activeChannel && !activeChannelOffline) {
            hasStartedPlaying = true;
            clearPreRollTimers();
            setPlayerStatus("live");
            if (autoMuted && elVideo.muted) {
                elUnmuteBtn.hidden = false;
            }
        }
    });
    elVideo.addEventListener("volumechange", () => {
        if (!elVideo.muted) {
            autoMuted = false;
            elUnmuteBtn.hidden = true;
        }
    });
    elVideo.addEventListener("waiting", () => {
        if (state.activeChannel &&
            !activeChannelOffline &&
            elErrorBox.hidden &&
            elClickPlayBox.hidden) {
            elSpinner.hidden = false;
            elStatusText.textContent = "Buffering live stream…";
        }
    });
    elVideo.addEventListener("error", () => {
        if (activeChannelOffline ||
            !state.activeChannel ||
            mpegtsPlayer ||
            hlsPlayer ||
            !elErrorBox.hidden) {
            return;
        }
        setPlayerStatus("error", "Playback failed. Try Retry or MPEG-TS mode.");
    });
    const openChannelOverlay = (chno, { updateUrl = true, replaceUrl = false, fromDeepLink = false, } = {}) => {
        const parsedChno = typeof chno === "number"
            ? chno
            : parseChannelParam(chno !== undefined ? String(chno) : "");
        const targetChno = parsedChno !== null ? parsedChno : Number(chno);
        const ch = state.channels.find((c) => c.chno === targetChno);
        if (!ch)
            return;
        overlaySeq += 1;
        const wasHidden = elOverlay.hidden;
        if (wasHidden && document.activeElement instanceof HTMLElement) {
            lastFocusedBeforePlayer = document.activeElement;
        }
        state.activeChannel = ch;
        activeChannelOffline = false;
        setOfflineControlsDisabled(false);
        guidePanel.reset();
        elPlayerLogoWrap.innerHTML = renderLogoHtml(ch);
        elPlayerChno.textContent = formatChannelNumber(ch);
        elPlayerName.textContent = ch.name;
        elPlayerCategory.textContent = `${ch.callsign ? `${ch.callsign} • ` : ""}${ch.category_name}`;
        if (ch.quality_tier && ch.quality_tier !== "unknown") {
            elPlayerQuality.hidden = false;
            elPlayerQuality.className = `quality-badge ${qualityBadgeClass(ch.quality_tier)}`;
            elPlayerQuality.textContent = ch.quality_tier.toUpperCase();
        }
        else {
            elPlayerQuality.hidden = true;
        }
        elOverlay.hidden = false;
        document.body.style.overflow = "hidden";
        if (wasHidden) {
            requireEl("close-player-btn").focus();
        }
        if (updateUrl) {
            syncUrlFromState({ replace: replaceUrl });
        }
        void guidePanel.loadForChannel(ch);
        startPlayback(ch, { preferMuted: fromDeepLink });
    };
    const closeOverlay = async ({ updateUrl = true, replaceUrl = false, restoreFocusOnClose = true, } = {}) => {
        const mySeq = ++overlaySeq;
        if (isFullscreenActive()) {
            await exitActiveFullscreen();
        }
        if (mySeq !== overlaySeq)
            return;
        const wasOffline = activeChannelOffline;
        state.activeChannel = null;
        activeChannelOffline = false;
        setOfflineControlsDisabled(false);
        guidePanel.reset();
        elOverlay.hidden = true;
        if (!elSettingsOverlay || elSettingsOverlay.hidden) {
            document.body.style.overflow = "";
        }
        destroyActivePlayers(!wasOffline);
        if (updateUrl) {
            syncUrlFromState({ replace: replaceUrl });
        }
        const toRestore = lastFocusedBeforePlayer;
        lastFocusedBeforePlayer = null;
        if (restoreFocusOnClose) {
            const fallback = typeof document.getElementById === "function"
                ? document.getElementById("refresh-btn") ||
                    document.getElementById("search-input")
                : null;
            restoreFocus(toRestore, fallback);
        }
    };
    const toggleFullscreen = async () => {
        if (activeChannelOffline)
            return;
        const webkitStage = elPlayerStage;
        try {
            if (isFullscreenActive()) {
                await exitActiveFullscreen();
            }
            else if (typeof elVideo.requestFullscreen === "function") {
                await elVideo.requestFullscreen();
            }
            else if (typeof elVideo.webkitRequestFullscreen === "function") {
                await elVideo.webkitRequestFullscreen();
            }
            else if (typeof elVideo.webkitEnterFullscreen === "function") {
                elVideo.webkitEnterFullscreen();
            }
            else if (typeof elPlayerStage.requestFullscreen === "function") {
                await elPlayerStage.requestFullscreen();
            }
            else if (typeof webkitStage.webkitRequestFullscreen === "function") {
                await webkitStage.webkitRequestFullscreen();
            }
        }
        catch {
            // Ignore fullscreen permission errors.
        }
    };
    const stepChannel = (delta) => {
        if (!state.activeChannel)
            return;
        const activeChno = state.activeChannel.chno;
        const rawPool = state.filteredChannels.length > 0
            ? state.filteredChannels
            : state.channels;
        const pool = activeChannelOffline
            ? rawPool.filter((c) => c.chno !== activeChno)
            : rawPool;
        if (pool.length === 0)
            return;
        const idx = pool.findIndex((c) => c.chno === activeChno);
        let target;
        if (idx !== -1) {
            const nextIdx = (idx + delta + pool.length) % pool.length;
            target = pool[nextIdx];
        }
        else {
            const cmpDial = (a, b) => {
                const ta = dialSortTuple(a);
                const tb = dialSortTuple(b);
                return ta[0] !== tb[0] ? ta[0] - tb[0] : ta[1] - tb[1];
            };
            const curCh = state.activeChannel;
            if (delta >= 0) {
                target = pool.find((c) => cmpDial(c, curCh) > 0) ?? pool[0];
            }
            else {
                for (let i = pool.length - 1; i >= 0; i -= 1) {
                    const cand = pool[i];
                    if (cand && cmpDial(cand, curCh) < 0) {
                        target = cand;
                        break;
                    }
                }
                if (!target) {
                    target = pool[pool.length - 1];
                }
            }
        }
        if (target) {
            openChannelOverlay(target.chno);
        }
    };
    // Overlay button bindings
    requireEl("close-player-btn").addEventListener("click", () => {
        void closeOverlay();
    });
    elBackdrop.addEventListener("click", () => {
        void closeOverlay();
    });
    elUnmuteBtn.addEventListener("click", () => {
        elVideo.muted = false;
        autoMuted = false;
        elUnmuteBtn.hidden = true;
        if (elVideo.paused) {
            elVideo.play().catch(() => { });
        }
    });
    elClickPlayBtn.addEventListener("click", () => {
        elVideo.muted = false;
        autoMuted = false;
        elUnmuteBtn.hidden = true;
        elClickPlayBox.hidden = true;
        elVideo.play().catch(() => { });
    });
    elFullscreenBtn.addEventListener("click", () => {
        void toggleFullscreen();
    });
    elPlayerStage.addEventListener("dblclick", () => {
        if (activeChannelOffline)
            return;
        void toggleFullscreen();
    });
    requireEl("prev-ch-btn").addEventListener("click", () => stepChannel(-1));
    requireEl("next-ch-btn").addEventListener("click", () => stepChannel(1));
    const pipUnsupported = ("pictureInPictureEnabled" in document &&
        !document.pictureInPictureEnabled) ||
        (typeof HTMLVideoElement !== "undefined" &&
            typeof elVideo.requestPictureInPicture !== "function");
    if (pipUnsupported) {
        elPipBtn.hidden = true;
    }
    elPipBtn.addEventListener("click", async () => {
        if (activeChannelOffline)
            return;
        try {
            if (document.pictureInPictureElement) {
                await document.exitPictureInPicture();
            }
            else if (elVideo.requestPictureInPicture) {
                await elVideo.requestPictureInPicture();
            }
        }
        catch {
            // Ignore PiP rejection errors.
        }
    });
    for (const btn of modeButtons) {
        btn.addEventListener("click", () => {
            if (activeChannelOffline)
                return;
            state.streamMode = btn.dataset["mode"] === "hls" ? "hls" : "mpegts";
            syncModeButtons();
            syncUrlFromState({ replace: true });
            if (state.activeChannel)
                startPlayback(state.activeChannel);
        });
    }
    elCloseOfflineBtn?.addEventListener("click", () => {
        void closeOverlay();
    });
    elRetryBtn.addEventListener("click", () => {
        if (activeChannelOffline)
            return;
        if (state.activeChannel)
            startPlayback(state.activeChannel);
    });
    elSwitchModeBtn.addEventListener("click", () => {
        if (activeChannelOffline)
            return;
        state.streamMode = state.streamMode === "mpegts" ? "hls" : "mpegts";
        syncModeButtons();
        syncUrlFromState({ replace: true });
        if (state.activeChannel)
            startPlayback(state.activeChannel);
    });
    return {
        openChannelOverlay,
        closeOverlay,
        markActiveChannelOffline,
        isActiveChannelOffline,
        refreshActiveOverlayEpg,
        tickOverlayEpg,
        toggleFullscreen,
        stepChannel,
        destroyActivePlayers,
    };
};
