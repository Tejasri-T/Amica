import {
  clearApprovalDraftCache,
  createEmailApprovalCard,
} from '../components/emailApprovalCard';
import { mergePendingActionsWithReceipts } from '../components/emailApprovalUtils';
import { clearChildren, createSidebarToggleButton, el, setStaticSvg } from '../dom';
import { ICONS } from '../icons';
import { attachStreamingCursor, renderMarkdownInto } from '../markdown';
import type { EmailPendingActionItem } from '../services/email';
import {
  AudioRecorderController,
  formatElapsedSeconds,
  getVoiceSupportStatus,
  mergeTranscriptIntoDraft,
} from '../services/transcription';
import {
  API_BASE,
  THREAD_STORAGE_KEY,
  generateRequestId,
  generateThreadId,
  getEffectiveVibe,
  getTimeString,
  getVibeLabel,
  isVibeId,
  state,
  writeStorage,
  type ChatMessage,
} from '../state';
import { fetchBriefing, initBriefingSlot, isBriefingVisible } from './briefing';
import { computeTextareaLayout, getChatInputKeyAction } from './chatInputUtils';
import { markHealthCacheDirty } from './health';

let panelEl: HTMLElement | null = null;
let messagesContainer: HTMLElement | null = null;
let messageListEl: HTMLElement | null = null;
let pendingActionsSlot: HTMLElement | null = null;
let onOpenEmailPanel: (() => void) | null = null;
let briefingSlot: HTMLElement | null = null;
let errorSlot: HTMLElement | null = null;
let msgCountEl: HTMLElement | null = null;
let chatInputEl: HTMLTextAreaElement | null = null;
let micBtnEl: HTMLButtonElement | null = null;
let sendBtnEl: HTMLButtonElement | null = null;
let voiceBarSlot: HTMLElement | null = null;
let voiceErrorSlot: HTMLElement | null = null;
let newChatBtnEl: HTMLButtonElement | null = null;
let refreshBriefingBtnEl: HTMLButtonElement | null = null;
let refreshBriefingLabelEl: HTMLSpanElement | null = null;
let vibePillSlot: HTMLElement | null = null;
let vibeUpdating = false;
let activeAbortController: AbortController | null = null;
let voiceRecorder: AudioRecorderController | null = null;
let pagehideBound = false;
const newConversationListeners = new Set<() => void>();

export function onNewConversation(listener: () => void): () => void {
  newConversationListeners.add(listener);
  return () => {
    newConversationListeners.delete(listener);
  };
}

function scrollToBottom(): void {
  if (messagesContainer) {
    messagesContainer.scrollTop = messagesContainer.scrollHeight;
  }
}

function resizeChatInput(): void {
  if (!chatInputEl) return;
  chatInputEl.style.height = 'auto';
  const { heightPx, overflowY } = computeTextareaLayout(chatInputEl.scrollHeight);
  chatInputEl.style.height = heightPx > 0 ? `${heightPx}px` : '';
  chatInputEl.style.overflowY = overflowY;
}

function isVoiceBusy(): boolean {
  return (
    state.voiceState === 'REQUESTING_PERMISSION' ||
    state.voiceState === 'RECORDING' ||
    state.voiceState === 'FINALIZING' ||
    state.voiceState === 'TRANSCRIBING'
  );
}

function renderVoiceBar(): void {
  if (!voiceBarSlot) return;
  clearChildren(voiceBarSlot);

  const vs = state.voiceState;
  if (
    vs !== 'REQUESTING_PERMISSION' &&
    vs !== 'RECORDING' &&
    vs !== 'FINALIZING' &&
    vs !== 'TRANSCRIBING'
  ) {
    voiceBarSlot.style.display = 'none';
    return;
  }

  const bar = el('div', { className: 'voice-recording-bar' });
  const statusWrap = el('div', { className: 'voice-recording-status' });
  const dot = el('span', {
    className: vs === 'RECORDING' ? 'voice-recording-dot is-live' : 'voice-recording-dot',
  });

  let statusText = 'REQUESTING MICROPHONE...';
  if (vs === 'RECORDING') {
    statusText = `RECORDING · ${formatElapsedSeconds(state.voiceElapsedSeconds)}`;
  } else if (vs === 'FINALIZING') {
    statusText = 'FINALIZING AUDIO...';
  } else if (vs === 'TRANSCRIBING') {
    statusText = 'TRANSCRIBING...';
  }

  statusWrap.append(dot, el('span', { className: 'voice-recording-label', text: statusText }));

  const cancelBtn = el('button', {
    className: 'voice-cancel-btn',
    id: 'voice-cancel-btn',
    text: 'CANCEL',
    title: 'Discard voice recording',
    attrs: { type: 'button', 'data-action': 'cancel-voice' },
  });

  bar.append(statusWrap, cancelBtn);
  voiceBarSlot.appendChild(bar);
  voiceBarSlot.style.display = 'block';
}

function renderVoiceErrorBanner(): void {
  if (!voiceErrorSlot) return;
  clearChildren(voiceErrorSlot);

  if (!state.voiceError) {
    voiceErrorSlot.style.display = 'none';
    return;
  }

  const banner = el('div', { className: 'voice-error-banner' });
  const msgEl = el('span', { className: 'voice-error-text', text: state.voiceError });
  const dismissBtn = el('button', {
    className: 'stream-dismiss-btn',
    text: 'DISMISS',
    attrs: { type: 'button', 'data-action': 'dismiss-voice-error' },
  });
  banner.append(msgEl, dismissBtn);
  voiceErrorSlot.appendChild(banner);
  voiceErrorSlot.style.display = 'block';
}

export function updateChatVibePill(): void {
  if (!vibePillSlot) return;
  clearChildren(vibePillSlot);

  const override = state.threadVibeOverride;
  if (override !== null) {
    const label = getVibeLabel(override).toUpperCase();
    const btn = el('button', {
      className: 'chat-vibe-pill is-override',
      id: 'chat-vibe-pill',
      text: `OVERRIDE: ${label} ×`,
      title: 'Temporary personality override for this chat — click to reset to Settings default',
      attrs: { type: 'button', 'data-action': 'reset-thread-vibe' },
    });
    btn.disabled = state.isStreaming || state.historyLoading || vibeUpdating;
    vibePillSlot.appendChild(btn);
    return;
  }

  const effective = getEffectiveVibe();
  const label = getVibeLabel(effective).toUpperCase();
  vibePillSlot.appendChild(
    el('span', {
      className: 'chat-vibe-pill',
      id: 'chat-vibe-pill',
      text: `VIBE: ${label}`,
      title: 'Active personality preset',
    })
  );
}

function syncVibeMetadata(savedVibe?: unknown, vibeOverride?: unknown): void {
  if (isVibeId(savedVibe)) {
    state.personality.vibe = savedVibe;
  }
  if (vibeOverride === null) {
    state.threadVibeOverride = null;
  } else if (isVibeId(vibeOverride)) {
    state.threadVibeOverride = vibeOverride;
  }
  updateChatVibePill();
}

async function resetThreadVibeOverride(): Promise<void> {
  if (state.isStreaming || state.historyLoading || vibeUpdating) return;
  vibeUpdating = true;
  updateChatVibePill();
  try {
    const res = await fetch(
      `${API_BASE}/chat/history/${encodeURIComponent(state.threadId)}/vibe`,
      {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ vibe: null }),
      }
    );
    if (!res.ok) {
      throw new Error(`Server error: ${res.status}`);
    }
    const data = (await res.json()) as {
      saved_vibe?: unknown;
      vibe_override?: unknown;
    };
    syncVibeMetadata(data.saved_vibe, data.vibe_override ?? null);
  } catch (err) {
    console.warn('Failed to reset thread vibe override:', err);
  } finally {
    vibeUpdating = false;
    updateChatVibePill();
  }
}

function updateHeaderControls(): void {
  const voiceBusy = isVoiceBusy();
  const vs = state.voiceState;

  updateChatVibePill();

  if (msgCountEl) {
    msgCountEl.textContent = `${state.messages.length} MESSAGES`;
  }
  if (chatInputEl) {
    chatInputEl.disabled = state.historyLoading || voiceBusy;
    if (state.historyLoading) {
      chatInputEl.placeholder = 'Restoring conversation history...';
    } else if (vs === 'RECORDING') {
      chatInputEl.placeholder = 'Listening... click stop when finished';
    } else if (vs === 'TRANSCRIBING' || vs === 'FINALIZING') {
      chatInputEl.placeholder = 'Transcribing voice message...';
    } else if (vs === 'REQUESTING_PERMISSION') {
      chatInputEl.placeholder = 'Waiting for microphone permission...';
    } else {
      chatInputEl.placeholder = 'Enter your message...';
    }
  }
  if (micBtnEl) {
    const support = getVoiceSupportStatus();
    const isRecording = vs === 'RECORDING';
    const isTranscribing = vs === 'TRANSCRIBING' || vs === 'FINALIZING';
    const isRequesting = vs === 'REQUESTING_PERMISSION';

    micBtnEl.classList.toggle('is-recording', isRecording);
    micBtnEl.classList.toggle('is-transcribing', isTranscribing || isRequesting);

    const nextMode = isRecording ? 'stop' : 'mic';
    if (micBtnEl.dataset.iconMode !== nextMode) {
      micBtnEl.dataset.iconMode = nextMode;
      setStaticSvg(micBtnEl, isRecording ? ICONS.stop : ICONS.mic);
    }

    const label = !support.supported
      ? support.reason || 'Voice input unsupported'
      : isRecording
        ? 'Stop recording and transcribe'
        : isTranscribing
          ? 'Transcribing audio...'
          : isRequesting
            ? 'Requesting microphone permission...'
            : 'Record voice message';

    micBtnEl.title = label;
    micBtnEl.setAttribute('aria-label', label);
    micBtnEl.disabled =
      !support.supported ||
      state.historyLoading ||
      state.isStreaming ||
      isTranscribing ||
      isRequesting;
  }
  if (sendBtnEl) {
    const nextAction = state.isStreaming ? 'stop-stream' : 'send-chat';
    if (sendBtnEl.dataset.action !== nextAction) {
      sendBtnEl.dataset.action = nextAction;
      sendBtnEl.classList.toggle('is-stop', state.isStreaming);
      const label = state.isStreaming ? 'Stop generating' : 'Send message';
      sendBtnEl.title = label;
      sendBtnEl.setAttribute('aria-label', label);
      setStaticSvg(sendBtnEl, state.isStreaming ? ICONS.stop : ICONS.send);
    }
    sendBtnEl.disabled = state.isStreaming ? false : state.historyLoading || voiceBusy;
  }
  if (newChatBtnEl) {
    newChatBtnEl.disabled = state.isStreaming || state.historyLoading || voiceBusy;
  }
  if (refreshBriefingBtnEl) {
    refreshBriefingBtnEl.style.display = isBriefingVisible() ? 'none' : 'inline-flex';
    refreshBriefingBtnEl.disabled = state.briefingLoading;
    refreshBriefingBtnEl.classList.toggle('is-loading', state.briefingLoading);
    if (refreshBriefingLabelEl) {
      refreshBriefingLabelEl.textContent = state.briefingLoading ? 'CHECKING...' : 'BRIEFING';
    }
  }
  renderVoiceBar();
  renderVoiceErrorBanner();
}

function createMessageElement(msg: ChatMessage, msgIndex: number): HTMLElement {
  const wrap = el('div', {
    className: `chat-message ${msg.role}`,
    attrs: { 'data-msg-index': String(msgIndex) },
  });
  const sender = el('div', {
    className: 'message-sender',
    text: msg.role === 'user' ? 'YOU' : 'AMICA',
  });
  const bubble =
    msg.role === 'assistant'
      ? el('div', { className: 'message-bubble markdown-body' })
      : el('div', { className: 'message-bubble', text: msg.content });
  if (msg.role === 'assistant') {
    renderMarkdownInto(bubble, msg.content);
  }
  const timeEl = el('div', { className: 'message-time', text: msg.timestamp });
  wrap.append(sender, bubble, timeEl);
  return wrap;
}

function handlePendingActionUpdated(updated: EmailPendingActionItem): void {
  const idx = state.pendingEmailActions.findIndex((a) => a.id === updated.id);
  if (idx >= 0) {
    state.pendingEmailActions[idx] = updated;
  } else {
    state.pendingEmailActions.push(updated);
  }
  renderPendingEmailActions();
}

export function renderPendingEmailActions(): void {
  if (!pendingActionsSlot) return;
  clearChildren(pendingActionsSlot);

  if (state.historyLoading || state.pendingEmailActions.length === 0) {
    pendingActionsSlot.style.display = 'none';
    return;
  }

  for (const action of state.pendingEmailActions) {
    pendingActionsSlot.appendChild(
      createEmailApprovalCard(
        action,
        {
          onActionUpdated: handlePendingActionUpdated,
          onOpenEmailSettings: onOpenEmailPanel ?? undefined,
        },
        { variant: 'chat' },
      ),
    );
  }
  pendingActionsSlot.style.display = 'flex';
}

function syncPendingEmailActionsFromServer(raw: unknown): void {
  if (!Array.isArray(raw)) return;
  const incoming = raw.filter(
    (item): item is EmailPendingActionItem =>
      Boolean(item) && typeof item === 'object' && typeof (item as { id?: unknown }).id === 'string',
  );
  state.pendingEmailActions = mergePendingActionsWithReceipts(
    state.pendingEmailActions,
    incoming,
  );
  renderPendingEmailActions();
}

function createWelcomeView(): HTMLElement {
  const wrap = el('div', { className: 'welcome-screen' });
  const iconWrap = el('div', { className: 'welcome-icon' });
  setStaticSvg(iconWrap, ICONS.welcomeIcon);

  const title = el('div', { className: 'welcome-title', text: 'Welcome to Amica' });
  const subtitle = el('div', {
    className: 'welcome-subtitle',
    text: 'Your AI-powered personal life assistant. I can help you manage tasks, organize schedules, set reminders, and more. Start a conversation below.',
  });

  const chips = el('div', { className: 'welcome-chips' });
  const presets = [
    { label: 'What can you do?', prompt: 'Hi Amica, what can you help me with?' },
    { label: 'Plan my day', prompt: 'Help me organize and prioritize my tasks for today.' },
    { label: 'Add a task', prompt: 'I want to add a task. Help me get started.' },
    { label: 'Schedule something', prompt: 'Help me schedule something at a specific date and time.' },
  ];
  for (const preset of presets) {
    chips.appendChild(
      el('button', {
        className: 'welcome-chip',
        text: preset.label,
        attrs: { type: 'button', 'data-prompt': preset.prompt },
      })
    );
  }

  wrap.append(iconWrap, title, subtitle, chips);
  return wrap;
}

function createHydratingView(): HTMLElement {
  const wrap = el('div', { className: 'panel-loading' });
  const indicator = el('div', { className: 'typing-indicator' });
  indicator.append(
    el('div', { className: 'typing-dot' }),
    el('div', { className: 'typing-dot' }),
    el('div', { className: 'typing-dot' })
  );
  wrap.append(indicator, el('span', { text: 'Restoring conversation history...' }));
  return wrap;
}

export function renderStreamErrorBanner(): void {
  if (!errorSlot) return;
  clearChildren(errorSlot);

  if (!state.streamError) {
    errorSlot.style.display = 'none';
    return;
  }

  const banner = el('div', { className: 'stream-error-banner' });
  const msgEl = el('span', { className: 'stream-error-text', text: state.streamError.message });
  const btnGroup = el('div', { className: 'stream-error-actions' });
  const retryBtn = el('button', {
    className: 'stream-retry-btn',
    text: 'RETRY',
    attrs: { type: 'button', 'data-action': 'retry-stream' },
  });
  if (state.isStreaming) {
    retryBtn.setAttribute('disabled', 'true');
  }
  const dismissBtn = el('button', {
    className: 'stream-dismiss-btn',
    text: 'DISMISS',
    attrs: { type: 'button', 'data-action': 'dismiss-stream-error' },
  });

  btnGroup.append(retryBtn, dismissBtn);
  banner.append(msgEl, btnGroup);
  errorSlot.appendChild(banner);
  errorSlot.style.display = 'block';
}

export function renderChatMessages(): void {
  if (!messageListEl) return;
  clearChildren(messageListEl);

  if (state.historyLoading) {
    messageListEl.appendChild(createHydratingView());
  } else if (state.messages.length === 0) {
    messageListEl.appendChild(createWelcomeView());
  } else {
    state.messages.forEach((msg, idx) => {
      messageListEl?.appendChild(createMessageElement(msg, idx));
    });
  }

  renderPendingEmailActions();
  updateHeaderControls();
  renderStreamErrorBanner();
  scrollToBottom();
}

function buildStreamingAssistantElements(msgIndex: number): {
  root: HTMLElement;
  bubble: HTMLElement;
  cursor: HTMLElement;
  timeEl: HTMLElement;
} {
  const root = el('div', {
    className: 'chat-message assistant',
    attrs: { 'data-msg-index': String(msgIndex) },
  });
  const sender = el('div', { className: 'message-sender', text: 'AMICA' });
  const bubble = el('div', {
    className: 'message-bubble markdown-body streaming',
    id: 'streaming-bubble',
  });
  const cursor = el('span', { className: 'streaming-cursor' });
  const timeEl = el('div', { className: 'message-time', text: getTimeString() });

  bubble.appendChild(cursor);
  root.append(sender, bubble, timeEl);
  return { root, bubble, cursor, timeEl };
}

async function* streamMessage(
  message: string,
  requestId: string,
  signal: AbortSignal
): AsyncGenerator<string, void> {
  const res = await fetch(`${API_BASE}/chat/stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      message,
      thread_id: state.threadId,
      request_id: requestId,
    }),
    signal,
  });

  if (res.status === 409) {
    throw new Error('Request is already in progress on the server. Click Retry in a moment.');
  }
  if (!res.ok) {
    throw new Error(`Server error (${res.status})`);
  }

  const reader = res.body?.getReader();
  if (!reader) throw new Error('No response body received from stream');

  const decoder = new TextDecoder();
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;

    buffer += decoder.decode(value, { stream: true });
    const lines = buffer.split('\n');
    buffer = lines.pop() ?? '';

    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line || !line.startsWith('data: ')) continue;

      try {
        const data = JSON.parse(line.slice(6)) as {
          token?: string;
          done?: boolean;
          error?: string;
          saved_vibe?: unknown;
          vibe_override?: unknown;
          effective_vibe?: unknown;
          pending_email_actions?: unknown;
        };
        if (data.token) {
          yield data.token;
        } else if (data.done) {
          syncVibeMetadata(data.saved_vibe, data.vibe_override);
          if (data.pending_email_actions !== undefined) {
            syncPendingEmailActionsFromServer(data.pending_email_actions);
          }
          return;
        } else if (data.error) {
          throw new Error(data.error);
        }
      } catch (parseErr) {
        if (!(parseErr instanceof SyntaxError)) {
          throw parseErr;
        }
        console.warn('Skipping malformed SSE data:', line);
      }
    }
  }
}

async function executeStreamAttempt(
  prompt: string,
  requestId: string,
  existingAssistantIndex: number | null
): Promise<void> {
  if (!messageListEl) return;

  state.isStreaming = true;
  state.streamError = null;
  renderStreamErrorBanner();
  updateHeaderControls();

  // Remove welcome screen if it is currently displayed
  const welcome = messageListEl.querySelector('.welcome-screen');
  if (welcome) welcome.remove();

  let assistantMsg: ChatMessage;
  let assistantIndex: number;
  let bubble: HTMLElement;
  let cursor: HTMLElement;
  let timeEl: HTMLElement;

  if (
    existingAssistantIndex !== null &&
    existingAssistantIndex >= 0 &&
    existingAssistantIndex < state.messages.length &&
    state.messages[existingAssistantIndex]?.role === 'assistant'
  ) {
    assistantIndex = existingAssistantIndex;
    assistantMsg = state.messages[assistantIndex];
    assistantMsg.content = '';
    const existingDom = messageListEl.querySelector<HTMLElement>(
      `[data-msg-index="${assistantIndex}"]`,
    );
    const built = buildStreamingAssistantElements(assistantIndex);
    if (existingDom) {
      messageListEl.replaceChild(built.root, existingDom);
    } else {
      messageListEl.appendChild(built.root);
    }
    ({ bubble, cursor, timeEl } = built);
  } else {
    assistantMsg = {
      role: 'assistant',
      content: '',
      timestamp: getTimeString(),
    };
    state.messages.push(assistantMsg);
    assistantIndex = state.messages.length - 1;
    const built = buildStreamingAssistantElements(assistantIndex);
    messageListEl.appendChild(built.root);
    ({ bubble, cursor, timeEl } = built);
  }

  updateHeaderControls();
  scrollToBottom();

  let receivedTokens = false;
  let rafId: number | null = null;
  const abortController = new AbortController();
  activeAbortController = abortController;

  const renderStreamingMarkdown = (includeCursor: boolean): void => {
    renderMarkdownInto(bubble, assistantMsg.content);
    if (includeCursor) {
      attachStreamingCursor(bubble, cursor);
    }
    scrollToBottom();
  };

  const scheduleStreamingRender = (): void => {
    if (rafId !== null) return;
    rafId = window.requestAnimationFrame(() => {
      rafId = null;
      renderStreamingMarkdown(true);
    });
  };

  const cancelScheduledRender = (): void => {
    if (rafId !== null) {
      window.cancelAnimationFrame(rafId);
      rafId = null;
    }
  };

  try {
    for await (const token of streamMessage(prompt, requestId, abortController.signal)) {
      receivedTokens = true;
      assistantMsg.content += token;
      scheduleStreamingRender();
    }
    if (abortController.signal.aborted) {
      throw new DOMException('Response stopped by user', 'AbortError');
    }

    cancelScheduledRender();
    renderStreamingMarkdown(false);
    assistantMsg.timestamp = getTimeString();
    timeEl.textContent = assistantMsg.timestamp;
    bubble.classList.remove('streaming');
    bubble.removeAttribute('id');
    cursor.remove();

    // Refresh proactive briefing in the background in case tasks changed
    void fetchBriefing(false);
    markHealthCacheDirty();
  } catch (err) {
    const wasAborted =
      abortController.signal.aborted ||
      (err instanceof DOMException && err.name === 'AbortError');
    if (!wasAborted) {
      console.error('Streaming error:', err);
    }
    cancelScheduledRender();
    bubble.classList.remove('streaming');
    bubble.removeAttribute('id');
    cursor.remove();

    let keptIndex: number | null = assistantIndex;
    if (!receivedTokens && !assistantMsg.content) {
      // Remove empty assistant placeholder so retry/stop stays tidy
      const domNode = messageListEl.querySelector(`[data-msg-index="${assistantIndex}"]`);
      if (domNode) domNode.remove();
      state.messages.splice(assistantIndex, 1);
      // Re-index remaining nodes so subsequent lookups stay accurate
      Array.from(messageListEl.querySelectorAll<HTMLElement>('[data-msg-index]')).forEach(
        (node, idx) => {
          node.dataset.msgIndex = String(idx);
        },
      );
      keptIndex = null;
    } else {
      renderStreamingMarkdown(false);
      if (wasAborted) {
        assistantMsg.timestamp = getTimeString();
        timeEl.textContent = assistantMsg.timestamp;
      }
    }

    if (!wasAborted) {
      const detail =
        err instanceof Error && err.message
          ? err.message
          : 'Connection interrupted during response.';
      state.streamError = {
        message: receivedTokens
          ? `Stream interrupted (${detail}). Partial response preserved — click Retry to continue.`
          : `Unable to complete request (${detail}). Click Retry to try again safely.`,
        prompt,
        requestId,
        assistantMsgIndex: keptIndex,
      };
    }
  } finally {
    if (activeAbortController === abortController) {
      activeAbortController = null;
    }
    state.isStreaming = false;
    updateHeaderControls();
    renderStreamErrorBanner();
    scrollToBottom();
    if (state.activeTab === 'chat' && !state.historyLoading) {
      chatInputEl?.focus();
    }
  }
}

export async function sendChatMessage(overrideText?: string): Promise<void> {
  const raw = overrideText ?? chatInputEl?.value ?? '';
  const text = raw.trim();
  if (!text || state.isStreaming || state.historyLoading) return;

  if (!overrideText && chatInputEl) {
    chatInputEl.value = '';
    resizeChatInput();
  }

  // Remove welcome view before appending user bubble
  const welcome = messageListEl?.querySelector('.welcome-screen');
  if (welcome) welcome.remove();

  const userMsg: ChatMessage = {
    role: 'user',
    content: text,
    timestamp: getTimeString(),
  };
  state.messages.push(userMsg);
  if (messageListEl) {
    messageListEl.appendChild(createMessageElement(userMsg, state.messages.length - 1));
  }
  updateHeaderControls();
  scrollToBottom();

  const requestId = generateRequestId();
  await executeStreamAttempt(text, requestId, null);
}

async function retryFailedStream(): Promise<void> {
  if (!state.streamError || state.isStreaming) return;
  const { prompt, requestId, assistantMsgIndex } = state.streamError;
  await executeStreamAttempt(prompt, requestId, assistantMsgIndex);
}

function parseHistoryMessages(rawMessages: unknown): ChatMessage[] {
  if (!Array.isArray(rawMessages)) return [];
  return rawMessages
    .filter(
      (m): m is { role: 'user' | 'assistant'; content: string } =>
        Boolean(m) &&
        typeof m === 'object' &&
        ((m as { role?: unknown }).role === 'user' ||
          (m as { role?: unknown }).role === 'assistant') &&
        typeof (m as { content?: unknown }).content === 'string' &&
        (m as { content: string }).content.trim().length > 0
    )
    .map((m) => ({
      role: m.role,
      content: m.content,
      timestamp: 'HISTORY',
    }));
}

export async function fetchChatHistory(): Promise<void> {
  state.historyLoading = true;
  renderChatMessages();

  try {
    const res = await fetch(`${API_BASE}/chat/history/${encodeURIComponent(state.threadId)}`);
    if (!res.ok) throw new Error(`Server error: ${res.status}`);
    const data = (await res.json()) as {
      messages?: unknown;
      saved_vibe?: unknown;
      vibe_override?: unknown;
      pending_email_actions?: unknown;
    };
    syncVibeMetadata(data.saved_vibe, data.vibe_override ?? null);
    state.messages = parseHistoryMessages(data.messages);
    state.pendingEmailActions = [];
    clearApprovalDraftCache();
    syncPendingEmailActionsFromServer(data.pending_email_actions ?? []);
  } catch (err) {
    console.warn('Could not load chat history:', err);
    state.messages = [];
    state.pendingEmailActions = [];
  } finally {
    state.historyLoading = false;
    renderChatMessages();
  }
}

export async function loadThreadById(rawThreadId: string): Promise<void> {
  if (state.isStreaming || state.historyLoading || state.voiceState !== 'IDLE') {
    throw new Error('Finish the active response or voice recording before switching threads.');
  }

  const targetId = rawThreadId.trim();
  if (!targetId || targetId.includes('/')) {
    throw new Error('Invalid thread ID.');
  }

  if (targetId === state.threadId) {
    return;
  }

  state.historyLoading = true;
  try {
    let res: Response;
    try {
      res = await fetch(
        `${API_BASE}/chat/history/${encodeURIComponent(targetId)}?must_exist=true`
      );
    } catch {
      throw new Error('Failed to load thread (server error).');
    }

    if (res.status === 404) {
      throw new Error('Thread not available.');
    }
    if (res.status === 403) {
      throw new Error('Not authorized to access this conversation thread.');
    }
    if (!res.ok) {
      throw new Error('Failed to load thread (server error).');
    }

    let data: {
      messages?: unknown;
      saved_vibe?: unknown;
      vibe_override?: unknown;
      exists?: unknown;
      pending_email_actions?: unknown;
    };
    try {
      data = (await res.json()) as {
        messages?: unknown;
        saved_vibe?: unknown;
        vibe_override?: unknown;
        exists?: unknown;
        pending_email_actions?: unknown;
      };
    } catch {
      throw new Error('Failed to load thread (server error).');
    }

    if (!data || typeof data !== 'object') {
      throw new Error('Failed to load thread (server error).');
    }

    const loadedMessages = parseHistoryMessages(data.messages);
    if (data.exists === false || loadedMessages.length === 0) {
      throw new Error('Thread not available.');
    }

    // Atomic commit only after response is fetched and validated
    state.historyLoading = false;
    state.threadId = targetId;
    writeStorage(THREAD_STORAGE_KEY, targetId);
    state.messages = loadedMessages;
    state.streamError = null;
    state.pendingEmailActions = [];
    clearApprovalDraftCache();
    syncPendingEmailActionsFromServer(data.pending_email_actions ?? []);
    syncVibeMetadata(data.saved_vibe, data.vibe_override ?? null);
    renderChatMessages();
  } finally {
    state.historyLoading = false;
  }
}

export function startNewConversation(onSwitchToChat?: () => void): void {
  if (state.isStreaming || state.historyLoading) return;
  const nextThreadId = generateThreadId();
  state.threadId = nextThreadId;
  writeStorage(THREAD_STORAGE_KEY, nextThreadId);
  state.messages = [];
  state.streamError = null;
  state.historyLoading = false;
  state.threadVibeOverride = null;
  state.pendingEmailActions = [];
  clearApprovalDraftCache();
  for (const listener of newConversationListeners) {
    listener();
  }
  renderChatMessages();
  onSwitchToChat?.();
  chatInputEl?.focus();
}

export async function clearCurrentThreadContext(): Promise<boolean> {
  if (state.isStreaming || state.historyLoading) return false;
  const res = await fetch(`${API_BASE}/chat/history/${encodeURIComponent(state.threadId)}`, {
    method: 'DELETE',
  });
  if (!res.ok) {
    throw new Error(`Server error: ${res.status}`);
  }
  state.messages = [];
  state.streamError = null;
  state.historyLoading = false;
  state.threadVibeOverride = null;
  state.pendingEmailActions = [];
  clearApprovalDraftCache();
  renderChatMessages();
  return true;
}

export function focusChatInputIfReady(): void {
  if (state.activeTab === 'chat' && !state.historyLoading && !state.isStreaming) {
    chatInputEl?.focus();
  }
}

export function initChatPanel(container: HTMLElement, onOpenEmail?: () => void): void {
  panelEl = container;
  onOpenEmailPanel = onOpenEmail ?? null;
  clearChildren(panelEl);

  // Header
  const header = el('div', { className: 'chat-header' });
  const headerLeft = el('div', { className: 'chat-header-left' });
  const sidebarToggleBtn = createSidebarToggleButton({ id: 'sidebar-toggle-btn' });
  const title = el('span', { className: 'chat-header-title', text: 'Communication Channel' });
  headerLeft.append(sidebarToggleBtn, title);
  const actions = el('div', { className: 'chat-header-actions' });

  vibePillSlot = el('span', { className: 'chat-vibe-slot', id: 'chat-vibe-slot' });
  msgCountEl = el('span', { className: 'chat-header-meta', id: 'msg-count', text: '0 MESSAGES' });

  refreshBriefingBtnEl = el('button', {
    className: 'new-chat-btn briefing-header-btn',
    id: 'refresh-briefing-btn',
    title: 'Check or refresh proactive briefing',
    attrs: { type: 'button', 'data-action': 'refresh-briefing' },
  });
  const refreshIcon = el('span', { className: 'briefing-btn-icon' });
  setStaticSvg(refreshIcon, ICONS.refresh);
  refreshBriefingLabelEl = el('span', { text: 'BRIEFING' });
  refreshBriefingBtnEl.append(refreshIcon, refreshBriefingLabelEl);

  newChatBtnEl = el('button', {
    className: 'new-chat-btn',
    id: 'new-chat-btn',
    title: 'Start a fresh conversation thread',
    attrs: { type: 'button', 'data-action': 'new-chat' },
  });
  const plusIcon = el('span');
  setStaticSvg(plusIcon, ICONS.plus);
  newChatBtnEl.append(plusIcon, el('span', { text: 'NEW CHAT' }));

  actions.append(vibePillSlot, msgCountEl, refreshBriefingBtnEl, newChatBtnEl);
  header.append(headerLeft, actions);

  // Proactive briefing slot
  briefingSlot = el('div', { className: 'briefing-slot', id: 'briefing-slot' });
  briefingSlot.style.display = 'none';
  initBriefingSlot(
    briefingSlot,
    (prompt) => {
      void sendChatMessage(prompt);
    },
    updateHeaderControls
  );

  // Messages area (message list separated from inline pending email approval cards)
  messagesContainer = el('div', { className: 'chat-messages', id: 'chat-messages' });
  messageListEl = el('div', { className: 'chat-message-list', id: 'chat-message-list' });
  pendingActionsSlot = el('div', {
    className: 'chat-pending-actions',
    id: 'chat-pending-actions',
  });
  pendingActionsSlot.style.display = 'none';
  messagesContainer.append(messageListEl, pendingActionsSlot);

  // Stream error banner slot
  errorSlot = el('div', { className: 'stream-error-slot', id: 'chat-stream-error' });
  errorSlot.style.display = 'none';

  // Input area
  const inputArea = el('div', { className: 'chat-input-area' });
  voiceErrorSlot = el('div', { className: 'voice-error-slot', id: 'voice-error-slot' });
  voiceErrorSlot.style.display = 'none';
  voiceBarSlot = el('div', { className: 'voice-recording-slot', id: 'voice-recording-slot' });
  voiceBarSlot.style.display = 'none';

  const wrapper = el('div', { className: 'chat-input-wrapper' });
  chatInputEl = el('textarea', {
    className: 'chat-input',
    id: 'chat-input',
    attrs: {
      rows: '1',
      placeholder: 'Restoring conversation history...',
      autocomplete: 'off',
    },
  });
  micBtnEl = el('button', {
    className: 'chat-mic-btn',
    id: 'mic-btn',
    title: 'Record voice message',
    attrs: { type: 'button', 'data-action': 'toggle-voice', 'aria-label': 'Record voice message' },
  });
  setStaticSvg(micBtnEl, ICONS.mic);
  micBtnEl.dataset.iconMode = 'mic';

  sendBtnEl = el('button', {
    className: 'chat-send-btn',
    id: 'send-btn',
    title: 'Send message',
    attrs: { type: 'button', 'data-action': 'send-chat', 'aria-label': 'Send message' },
  });
  setStaticSvg(sendBtnEl, ICONS.send);
  wrapper.append(chatInputEl, micBtnEl, sendBtnEl);

  const hint = el('div', {
    className: 'chat-input-hint',
    text: 'PRESS ENTER TO SEND · SHIFT+ENTER FOR NEW LINE · CLICK MIC FOR VOICE',
  });
  inputArea.append(voiceErrorSlot, voiceBarSlot, wrapper, hint);

  panelEl.append(header, briefingSlot, messagesContainer, errorSlot, inputArea);

  voiceRecorder?.dispose();
  voiceRecorder = new AudioRecorderController({
    callbacks: {
      onStateChange: (nextState, err) => {
        state.voiceState = nextState;
        state.voiceError = err ?? null;
        updateHeaderControls();
      },
      onElapsed: (seconds) => {
        state.voiceElapsedSeconds = seconds;
        renderVoiceBar();
      },
      onTranscript: (result) => {
        const clean = result.text.trim();
        if (!clean) {
          state.voiceError = 'No speech detected in recording.';
          updateHeaderControls();
          return;
        }
        state.voiceError = null;
        if (state.voiceAutoSend) {
          void sendChatMessage(clean);
        } else if (chatInputEl) {
          chatInputEl.value = mergeTranscriptIntoDraft(chatInputEl.value, clean);
          resizeChatInput();
          updateHeaderControls();
          chatInputEl.focus();
          const endPos = chatInputEl.value.length;
          chatInputEl.setSelectionRange(endPos, endPos);
        }
      },
    },
  });

  if (!pagehideBound && typeof window !== 'undefined') {
    pagehideBound = true;
    window.addEventListener('pagehide', () => {
      voiceRecorder?.dispose();
    });
  }

  // Attach listeners ONCE on panel root and input
  chatInputEl.addEventListener('input', resizeChatInput);

  chatInputEl.addEventListener('keydown', (event: KeyboardEvent) => {
    const action = getChatInputKeyAction(event, {
      isStreaming: state.isStreaming,
      isVoiceBusy: isVoiceBusy(),
      isHistoryLoading: state.historyLoading,
    });
    if (event.key === 'Enter' && !event.shiftKey && !(event.isComposing || event.keyCode === 229)) {
      event.preventDefault();
    }
    if (action === 'submit') {
      void sendChatMessage();
    }
  });

  panelEl.addEventListener('click', (event) => {
    const target = (event.target as HTMLElement | null)?.closest<HTMLElement>(
      '[data-action], .welcome-chip'
    );
    if (!target) return;

    if (target.classList.contains('welcome-chip')) {
      const prompt = target.dataset.prompt;
      if (prompt) void sendChatMessage(prompt);
      return;
    }

    const action = target.dataset.action;
    if (action === 'send-chat') {
      void sendChatMessage();
    } else if (action === 'toggle-voice') {
      if (!voiceRecorder || state.isStreaming || state.historyLoading) return;
      state.voiceError = null;
      if (voiceRecorder.getState() === 'RECORDING') {
        void voiceRecorder.stop();
      } else if (
        voiceRecorder.getState() === 'IDLE' ||
        voiceRecorder.getState() === 'ERROR'
      ) {
        void voiceRecorder.start();
      }
    } else if (action === 'cancel-voice') {
      voiceRecorder?.cancel();
    } else if (action === 'dismiss-voice-error') {
      state.voiceError = null;
      voiceRecorder?.dismissError();
      updateHeaderControls();
    } else if (action === 'stop-stream') {
      activeAbortController?.abort();
    } else if (action === 'new-chat') {
      startNewConversation();
    } else if (action === 'refresh-briefing') {
      void fetchBriefing(true);
    } else if (action === 'retry-stream') {
      void retryFailedStream();
    } else if (action === 'dismiss-stream-error') {
      state.streamError = null;
      renderStreamErrorBanner();
    } else if (action === 'reset-thread-vibe') {
      void resetThreadVibeOverride();
    }
  });

  renderChatMessages();
}
