import { clearChildren, createPanelHeader, el, setStaticSvg } from '../dom';
import { ICONS, VIBE_ICON_MAP } from '../icons';
import {
  disconnectEmail,
  fetchEmailStatus,
  fetchGmailAuthUrl,
  updateEmailSettings,
  type EmailStatusResponse,
} from '../services/email';
import {
  fetchTranscriptionStatus as fetchSttStatus,
  type TranscriptionStatus,
} from '../services/transcription';
import {
  API_BASE,
  getVibeLabel,
  isVibeId,
  setVoiceAutoSend,
  state,
  type PersonalityPreset,
  type VibeId,
} from '../state';
import {
  clearCurrentThreadContext,
  loadThreadById,
  onNewConversation,
  startNewConversation,
  updateChatVibePill,
} from './chat';

let panelEl: HTMLElement | null = null;
let onNavigateToChat: (() => void) | null = null;

interface HealthCheckState {
  status: 'idle' | 'checking' | 'online' | 'error';
  message: string;
  latencyMs: number | null;
}

interface LlmPoolModelStatus {
  id: string;
  provider: string;
  model: string;
  status: 'healthy' | 'cooling_down' | string;
  cooldown_remaining_seconds: number;
  healthy_keys: number;
  total_keys: number;
}

interface LlmProviderKeyStatus {
  label: string;
  quota_group: string;
  status: 'healthy' | 'cooling_down' | 'disabled_invalid' | string;
  cooldown_remaining_seconds: number | null;
  reason: string | null;
}

interface LlmStatusSnapshot {
  roulette_enabled?: boolean;
  strategy: 'priority' | 'round_robin';
  counters: {
    success_count: number;
    failure_count: number;
    fallback_count: number;
  };
  pools: {
    chat: LlmPoolModelStatus[];
    memory: LlmPoolModelStatus[];
  };
  providers: Record<string, LlmProviderKeyStatus[]>;
  last_used: Record<string, { model_id?: string; key_label?: string; at?: string }>;
}

const healthState: HealthCheckState = {
  status: 'idle',
  message: 'Click Check Health to verify backend connectivity.',
  latencyMs: null,
};

let threadFeedback: string | null = null;
let threadFeedbackIsError = false;
let copyFeedback = false;
let loadThreadMode = false;
let loadThreadDraft = '';
let loadThreadPending = false;
let unbindNewConversationHook: (() => void) | null = null;

const isThreadSwitchBlocked = (): boolean =>
  loadThreadPending ||
  state.isStreaming ||
  state.historyLoading ||
  state.voiceState !== 'IDLE';

let llmStatus: LlmStatusSnapshot | null = null;
let llmLoading = false;
let llmBusy = false;
let llmFeedback: string | null = null;

let sttStatus: TranscriptionStatus | null = null;
let sttLoading = false;
let sttError: string | null = null;

let emailSettingsStatus: EmailStatusResponse | null = null;
let emailSettingsBusy = false;
let emailSettingsFeedback: string | null = null;

async function refreshEmailSettingsStatus(): Promise<void> {
  try {
    emailSettingsStatus = await fetchEmailStatus();
  } catch {
    emailSettingsStatus = null;
  }
  renderSettingsPanel();
}

function renderEmailSettingsCard(): HTMLElement {
  const card = el('div', { className: 'settings-card', id: 'settings-email-card' });
  const connected = Boolean(emailSettingsStatus?.connected);
  const acct = emailSettingsStatus?.account;

  const head = el('div', { className: 'llm-card-header' });
  const titleWrap = el('div');
  titleWrap.append(
    el('div', { className: 'settings-card-title', text: 'Email Integration (Gmail v1)' }),
    el('div', {
      className: 'settings-card-desc',
      text: 'Defaults: Periodic every 180 min · In-app important-only alerts · Event-driven disabled · 30-day metadata window. No permanent local body or snippet storage.',
    })
  );
  head.append(
    titleWrap,
    el('span', {
      className: `settings-health-badge ${connected ? 'health-online' : 'health-warn'}`,
      text: connected ? 'CONNECTED' : emailSettingsStatus?.oauth_configured ? 'DISCONNECTED' : 'SETUP NEEDED',
    })
  );
  card.appendChild(head);

  if (connected && acct) {
    card.appendChild(
      el('div', {
        className: 'settings-feedback',
        text: `${acct.account_email} · Check every ${acct.check_interval_minutes} min · ${acct.monitoring_paused ? 'Paused' : 'Active'} · Alerts: ${acct.in_app_alerts_enabled ? acct.alert_threshold : 'off'}`,
      })
    );
    const actions = el('div', { className: 'settings-actions' });
    const pauseBtn = el('button', {
      className: 'settings-btn',
      text: acct.monitoring_paused ? 'RESUME MONITORING' : 'PAUSE MONITORING',
      attrs: { type: 'button', 'data-action': 'email-settings-toggle-pause' },
    });
    pauseBtn.disabled = emailSettingsBusy;

    const disconnectRetainBtn = el('button', {
      className: 'settings-btn',
      text: 'DISCONNECT (KEEP MEMORY)',
      attrs: { type: 'button', 'data-action': 'email-settings-disconnect-retain' },
    });
    disconnectRetainBtn.disabled = emailSettingsBusy;

    const disconnectDeleteBtn = el('button', {
      className: 'settings-btn settings-btn-danger',
      text: 'DISCONNECT & DELETE MEMORY',
      attrs: { type: 'button', 'data-action': 'email-settings-disconnect-delete' },
    });
    disconnectDeleteBtn.disabled = emailSettingsBusy;

    actions.append(pauseBtn, disconnectRetainBtn, disconnectDeleteBtn);
    card.appendChild(actions);
  } else if (emailSettingsStatus?.oauth_configured) {
    const connectBtn = el('button', {
      className: 'settings-btn settings-btn-primary',
      text: 'CONNECT GMAIL',
      attrs: { type: 'button', 'data-action': 'email-settings-connect' },
    });
    connectBtn.disabled = emailSettingsBusy;
    card.appendChild(connectBtn);
  } else {
    card.appendChild(
      el('div', {
        className: 'settings-feedback',
        text: `Configure ${emailSettingsStatus?.missing_env?.join(', ') || 'GOOGLE_OAUTH_CLIENT_ID & GOOGLE_OAUTH_CLIENT_SECRET'} in backend/.env to connect Gmail.`,
      })
    );
  }

  if (emailSettingsFeedback) {
    card.appendChild(el('div', { className: 'settings-feedback', text: emailSettingsFeedback }));
  }
  return card;
}

const PROVIDERS = ['google', 'openai', 'groq', 'anthropic', 'openai_compatible'] as const;

function buildBadgeClass(status: string): string {
  if (status === 'healthy') return 'settings-health-badge health-online';
  if (status === 'disabled_invalid') return 'settings-health-badge health-error';
  if (status === 'cooling_down') return 'settings-health-badge health-warn';
  return 'settings-health-badge';
}

function renderLlmRouletteCard(): HTMLElement {
  const card = el('div', { className: 'settings-card', id: 'settings-llm-card' });

  const headerRow = el('div', { className: 'llm-card-header' });
  const titleWrap = el('div');
  titleWrap.append(
    el('div', { className: 'settings-card-title', text: 'Model Roulette & API Keys' }),
    el('div', {
      className: 'settings-card-desc',
      text: 'Inspect provider key health, reorder fallback models, switch routing strategy, or add runtime keys (in-memory only).',
    })
  );

  const modeBadgeText = llmLoading
    ? 'SYNCING...'
    : llmStatus
      ? llmStatus.roulette_enabled
        ? 'ROULETTE ACTIVE'
        : 'LEGACY MODE'
      : 'NOT LOADED';
  const modeBadgeClass =
    llmStatus?.roulette_enabled
      ? 'settings-health-badge health-online'
      : 'settings-health-badge';
  headerRow.append(titleWrap, el('span', { className: modeBadgeClass, text: modeBadgeText }));
  card.appendChild(headerRow);

  // Top Controls Bar
  const toolbar = el('div', { className: 'llm-toolbar' });
  const strategyLabel = el('label', {
    className: 'llm-inline-label',
    text: 'Strategy',
    attrs: { for: 'llm-strategy-select' },
  });
  const strategySelect = el('select', {
    className: 'llm-select',
    id: 'llm-strategy-select',
    attrs: { 'aria-label': 'Routing Strategy' },
  });
  for (const optVal of ['priority', 'round_robin'] as const) {
    const opt = el('option', {
      text: optVal === 'priority' ? 'priority (ordered)' : 'round_robin',
      attrs: { value: optVal },
    });
    if (llmStatus?.strategy === optVal) opt.selected = true;
    strategySelect.appendChild(opt);
  }
  strategySelect.disabled = llmBusy || !llmStatus || (llmStatus.pools.chat?.length ?? 0) === 0;

  const refreshBtn = el('button', {
    className: 'settings-btn',
    text: llmLoading ? 'REFRESHING...' : 'REFRESH',
    attrs: { type: 'button', 'data-action': 'llm-refresh' },
  });
  refreshBtn.disabled = llmLoading || llmBusy;

  const resetBtn = el('button', {
    className: 'settings-btn',
    text: 'RESET COOLDOWNS',
    attrs: { type: 'button', 'data-action': 'llm-reset-cooldowns' },
  });
  resetBtn.disabled = llmBusy;

  const reloadBtn = el('button', {
    className: 'settings-btn',
    text: 'RELOAD CONFIG',
    attrs: { type: 'button', 'data-action': 'llm-reload-config' },
  });
  reloadBtn.disabled = llmBusy;

  toolbar.append(strategyLabel, strategySelect, refreshBtn, resetBtn, reloadBtn);
  card.appendChild(toolbar);

  if (llmStatus) {
    // Counters & Last Used
    const counters = el('div', { className: 'llm-metrics-row' });
    counters.append(
      el('span', {
        className: 'llm-metric-pill',
        text: `SUCCESS: ${llmStatus.counters.success_count}`,
      }),
      el('span', {
        className: 'llm-metric-pill',
        text: `FALLBACKS: ${llmStatus.counters.fallback_count}`,
      }),
      el('span', {
        className: 'llm-metric-pill',
        text: `FAILURES: ${llmStatus.counters.failure_count}`,
      })
    );
    const lastChat = llmStatus.last_used?.chat;
    if (lastChat?.model_id) {
      counters.append(
        el('span', {
          className: 'llm-metric-pill',
          text: `LAST CHAT: ${lastChat.model_id} (${lastChat.key_label || '-'})`,
        })
      );
    }
    card.appendChild(counters);

    // Model Pools (Chat & Memory)
    for (const poolName of ['chat', 'memory'] as const) {
      const models = llmStatus.pools?.[poolName] || [];
      const poolSection = el('div', { className: 'llm-section' });
      poolSection.appendChild(
        el('div', {
          className: 'llm-section-title',
          text: `${poolName.toUpperCase()} POOL (${models.length})`,
        })
      );

      if (models.length === 0) {
        poolSection.appendChild(
          el('div', { className: 'settings-feedback', text: 'No models configured in this pool.' })
        );
      } else {
        const list = el('div', { className: 'llm-list' });
        models.forEach((m, index) => {
          const row = el('div', { className: 'llm-row' });
          const info = el('div', { className: 'llm-row-info' });
          info.append(
            el('span', { className: 'llm-row-primary', text: `${index + 1}. ${m.id}` }),
            el('span', {
              className: 'llm-row-sub',
              text: `${m.provider}:${m.model} · ${m.healthy_keys}/${m.total_keys} keys healthy`,
            })
          );

          const meta = el('div', { className: 'llm-row-actions' });
          const statusLabel =
            m.status === 'cooling_down'
              ? `COOLING (${m.cooldown_remaining_seconds}s)`
              : 'HEALTHY';
          meta.appendChild(el('span', { className: buildBadgeClass(m.status), text: statusLabel }));

          const upBtn = el('button', {
            className: 'settings-btn llm-mini-btn',
            text: '↑',
            title: 'Move higher in priority',
            attrs: {
              type: 'button',
              'data-action': 'llm-move-model',
              'data-pool': poolName,
              'data-index': String(index),
              'data-dir': '-1',
            },
          });
          upBtn.disabled = llmBusy || index === 0;

          const downBtn = el('button', {
            className: 'settings-btn llm-mini-btn',
            text: '↓',
            title: 'Move lower in priority',
            attrs: {
              type: 'button',
              'data-action': 'llm-move-model',
              'data-pool': poolName,
              'data-index': String(index),
              'data-dir': '1',
            },
          });
          downBtn.disabled = llmBusy || index === models.length - 1;

          meta.append(upBtn, downBtn);
          row.append(info, meta);
          list.appendChild(row);
        });
        poolSection.appendChild(list);
      }
      card.appendChild(poolSection);
    }

    // Provider Keys (Masked)
    const keysSection = el('div', { className: 'llm-section' });
    const providerEntries = Object.entries(llmStatus.providers || {});
    const totalKeyCount = providerEntries.reduce((acc, [, arr]) => acc + arr.length, 0);
    keysSection.appendChild(
      el('div', {
        className: 'llm-section-title',
        text: `PROVIDER API KEYS (${totalKeyCount})`,
      })
    );

    if (totalKeyCount === 0) {
      keysSection.appendChild(
        el('div', {
          className: 'settings-feedback',
          text: 'No provider API keys loaded. Add a key below or set environment variables.',
        })
      );
    } else {
      const keyList = el('div', { className: 'llm-list' });
      for (const [provider, keys] of providerEntries) {
        for (const k of keys) {
          const row = el('div', { className: 'llm-row' });
          const info = el('div', { className: 'llm-row-info' });
          info.append(
            el('span', { className: 'llm-row-primary', text: `${k.label} (${provider})` }),
            el('span', {
              className: 'llm-row-sub',
              text: `group: ${k.quota_group}${k.reason ? ` · reason: ${k.reason}` : ''}`,
            })
          );

          const actions = el('div', { className: 'llm-row-actions' });
          const badgeText =
            k.status === 'cooling_down'
              ? `COOLING (${k.cooldown_remaining_seconds ?? 0}s)`
              : k.status === 'disabled_invalid'
                ? 'DISABLED (401)'
                : 'HEALTHY';
          actions.appendChild(el('span', { className: buildBadgeClass(k.status), text: badgeText }));

          if (k.status !== 'healthy') {
            const keyResetBtn = el('button', {
              className: 'settings-btn llm-mini-btn',
              text: 'ENABLE',
              attrs: {
                type: 'button',
                'data-action': 'llm-reset-key',
                'data-provider': provider,
                'data-label': k.label,
              },
            });
            keyResetBtn.disabled = llmBusy;
            actions.appendChild(keyResetBtn);
          }

          const removeBtn = el('button', {
            className: 'settings-btn settings-btn-danger llm-mini-btn',
            text: 'REMOVE',
            attrs: {
              type: 'button',
              'data-action': 'llm-remove-key',
              'data-provider': provider,
              'data-label': k.label,
            },
          });
          removeBtn.disabled = llmBusy;
          actions.appendChild(removeBtn);

          row.append(info, actions);
          keyList.appendChild(row);
        }
      }
      keysSection.appendChild(keyList);
    }
    card.appendChild(keysSection);
  }

  // Add Key Form (in-memory only; secret never stored in JS state/storage)
  const addSection = el('div', { className: 'llm-section' });
  addSection.appendChild(el('div', { className: 'llm-section-title', text: 'ADD RUNTIME KEY' }));
  const form = el('form', { className: 'llm-add-key-form', id: 'llm-add-key-form' });

  const providerSelect = el('select', {
    className: 'llm-select',
    id: 'llm-key-provider',
    attrs: { 'aria-label': 'Provider' },
  });
  for (const p of PROVIDERS) {
    providerSelect.appendChild(el('option', { text: p, attrs: { value: p } }));
  }

  const secretInput = el('input', {
    className: 'settings-thread-input llm-key-input',
    id: 'llm-key-secret',
    attrs: {
      type: 'password',
      autocomplete: 'off',
      placeholder: 'API key secret (in-memory only)',
      'aria-label': 'API key secret',
    },
  });

  const labelInput = el('input', {
    className: 'settings-thread-input llm-key-meta-input',
    id: 'llm-key-label',
    attrs: {
      type: 'text',
      placeholder: 'Label (optional)',
      'aria-label': 'Key label',
    },
  });

  const groupInput = el('input', {
    className: 'settings-thread-input llm-key-meta-input',
    id: 'llm-key-group',
    attrs: {
      type: 'text',
      placeholder: 'Quota group (optional)',
      'aria-label': 'Quota group',
    },
  });

  const addBtn = el('button', {
    className: 'settings-btn settings-btn-primary',
    text: llmBusy ? 'SAVING...' : 'ADD KEY',
    attrs: { type: 'submit' },
  });
  addBtn.disabled = llmBusy;

  form.append(providerSelect, secretInput, labelInput, groupInput, addBtn);
  addSection.appendChild(form);
  card.appendChild(addSection);

  if (llmFeedback) {
    card.appendChild(el('div', { className: 'settings-feedback', text: llmFeedback }));
  }

  return card;
}

function renderVoiceInputCard(): HTMLElement {
  const card = el('div', { className: 'settings-card', id: 'settings-voice-card' });

  const headerRow = el('div', { className: 'llm-card-header' });
  const titleWrap = el('div');
  titleWrap.append(
    el('div', { className: 'settings-card-title', text: 'Voice Input (Speech-to-Text)' }),
    el('div', {
      className: 'settings-card-desc',
      text: 'Uses Groq Whisper (GROQ_API_KEY / GROQ_API_KEYS or a runtime groq key above) to transcribe microphone recordings.',
    })
  );

  const badgeText = sttLoading
    ? 'CHECKING...'
    : sttStatus
      ? sttStatus.ready
        ? 'READY'
        : 'NOT CONFIGURED'
      : 'UNKNOWN';
  const badgeClass = sttStatus?.ready
    ? 'settings-health-badge health-online'
    : sttError
      ? 'settings-health-badge health-error'
      : 'settings-health-badge';
  headerRow.append(titleWrap, el('span', { className: badgeClass, text: badgeText }));
  card.appendChild(headerRow);

  if (sttStatus) {
    const pills = el('div', { className: 'llm-metrics-row' });
    pills.append(
      el('span', { className: 'llm-metric-pill', text: `PROVIDER: ${sttStatus.provider}` }),
      el('span', { className: 'llm-metric-pill', text: `MODEL: ${sttStatus.model}` }),
      el('span', {
        className: 'llm-metric-pill',
        text: `MAX SIZE: ${sttStatus.max_file_size_mb} MB`,
      })
    );
    card.appendChild(pills);
  }

  const toggleRow = el('label', {
    className: 'settings-toggle-row',
    attrs: { for: 'voice-auto-send-toggle' },
  });
  const checkbox = el('input', {
    className: 'settings-checkbox',
    id: 'voice-auto-send-toggle',
    attrs: { type: 'checkbox' },
  });
  checkbox.checked = state.voiceAutoSend;

  const toggleTextWrap = el('div', { className: 'settings-toggle-text' });
  toggleTextWrap.append(
    el('span', { className: 'settings-toggle-title', text: 'Auto-send voice transcripts' }),
    el('span', {
      className: 'settings-toggle-sub',
      text: 'When disabled, transcribed speech is placed into the chat box for review before sending.',
    })
  );

  toggleRow.append(checkbox, toggleTextWrap);
  card.appendChild(toggleRow);

  if (sttError) {
    card.appendChild(el('div', { className: 'settings-feedback', text: sttError }));
  }

  return card;
}

function renderPersonalityCard(): HTMLElement {
  const card = el('div', {
    className: 'settings-card settings-personality-card',
    id: 'settings-personality-card',
  });

  const activeVibe = state.personality.vibe;
  const activeLabel = getVibeLabel(activeVibe);

  const headerRow = el('div', { className: 'llm-card-header' });
  const titleWrap = el('div');
  titleWrap.append(
    el('div', { className: 'settings-card-title', text: "Personalization · Amica's Personality" }),
    el('div', {
      className: 'settings-card-desc',
      text: 'Choose how Amica communicates by default. Capabilities, safety boundaries, and memory privacy stay constant.',
    })
  );

  const activeBadge = el('span', {
    className: 'settings-health-badge health-online',
    id: 'personality-active-badge',
    text: state.personality.saving
      ? 'SAVING...'
      : `ACTIVE: ${activeLabel.toUpperCase()}`,
  });
  headerRow.append(titleWrap, activeBadge);
  card.appendChild(headerRow);

  if (state.personality.loading && state.personality.presets.length === 0) {
    card.appendChild(
      el('div', { className: 'settings-feedback', text: 'Loading personality presets...' })
    );
  } else if (state.personality.presets.length > 0) {
    const presetGrid = el('div', {
      className: 'personality-grid',
      attrs: { role: 'radiogroup', 'aria-label': 'Amica personality presets' },
    });

    for (const preset of state.personality.presets) {
      const isSelected = preset.id === activeVibe;
      const presetBtn = el('button', {
        className: `personality-preset-card${isSelected ? ' is-active' : ''}`,
        id: `personality-preset-${preset.id}`,
        attrs: {
          type: 'button',
          'data-action': 'select-vibe',
          'data-vibe': preset.id,
          role: 'radio',
          'aria-checked': isSelected ? 'true' : 'false',
        },
      });
      if (state.personality.saving) {
        presetBtn.disabled = true;
      }

      const topRow = el('div', { className: 'personality-preset-top' });
      const titleGroup = el('div', { className: 'personality-preset-title-group' });
      const iconWrap = el('span', { className: 'personality-preset-icon' });
      setStaticSvg(iconWrap, VIBE_ICON_MAP[preset.icon_key] || ICONS.vibe_warm);
      titleGroup.append(
        iconWrap,
        el('span', { className: 'personality-preset-label', text: preset.label })
      );
      topRow.appendChild(titleGroup);

      if (preset.is_default) {
        topRow.appendChild(
          el('span', { className: 'personality-default-badge', text: 'DEFAULT' })
        );
      }

      const tagline = el('div', {
        className: 'personality-preset-tagline',
        text: preset.tagline,
      });

      presetBtn.append(topRow, tagline);
      presetGrid.appendChild(presetBtn);
    }

    card.appendChild(presetGrid);

    const activePreset =
      state.personality.presets.find((p) => p.id === activeVibe) ??
      state.personality.presets[0];
    if (activePreset) {
      const preview = el('div', {
        className: 'personality-preview-strip',
        id: 'personality-preview-strip',
      });
      const previewHeader = el('div', { className: 'personality-preview-header' });
      previewHeader.append(
        el('span', { className: 'personality-preview-kicker', text: 'RESPONSE PREVIEW' }),
        el('span', {
          className: 'personality-preview-style',
          text: `${activePreset.label.toUpperCase()} STYLE`,
        })
      );
      const scenarioLine = el('div', {
        className: 'personality-preview-scenario',
        text: state.personality.previewScenario
          ? `Scenario: "${state.personality.previewScenario}"`
          : 'Sample response:',
      });
      const sampleBody = el('div', {
        className: 'personality-preview-sample',
        text: activePreset.sample_response,
      });
      preview.append(previewHeader, scenarioLine, sampleBody);
      card.appendChild(preview);
    }
  }

  const customRow = el('div', {
    className: 'personality-custom-row is-disabled',
    attrs: { 'aria-disabled': 'true' },
  });
  const customText = el('div', { className: 'personality-custom-text' });
  customText.append(
    el('div', { className: 'personality-custom-title', text: 'Custom Personality' }),
    el('div', {
      className: 'personality-custom-desc',
      text: 'Fine-tune verbosity, initiative, encouragement, and directness dimensions.',
    })
  );
  customRow.append(
    customText,
    el('span', { className: 'personality-future-badge', text: 'FUTURE FEATURE' })
  );
  card.appendChild(customRow);

  if (state.personality.error) {
    card.appendChild(
      el('div', {
        className: 'settings-feedback settings-feedback-error',
        text: state.personality.error,
      })
    );
  } else if (state.personality.feedback) {
    card.appendChild(
      el('div', { className: 'settings-feedback', text: state.personality.feedback })
    );
  }

  return card;
}

export function renderSettingsPanel(): void {
  if (!panelEl) return;
  const prevContent = panelEl.querySelector<HTMLElement>('.panel-content');
  const prevScrollTop = prevContent ? prevContent.scrollTop : 0;
  const activeEl = document.activeElement as HTMLInputElement | null;
  const restoreLoadInputFocus =
    loadThreadMode && activeEl?.id === 'settings-load-thread-input';
  const prevSelStart = restoreLoadInputFocus ? activeEl.selectionStart : null;
  const prevSelEnd = restoreLoadInputFocus ? activeEl.selectionEnd : null;

  clearChildren(panelEl);

  panelEl.appendChild(createPanelHeader('System Settings', 'PERSONALIZATION, THREAD & LLM ROULETTE'));
  const content = el('div', { className: 'panel-content' });

  const grid = el('div', { className: 'settings-grid' });

  // 1 & 2: Thread Controls Card
  const threadBlocked = isThreadSwitchBlocked();
  const threadCard = el('div', {
    className: loadThreadMode ? 'settings-card settings-card-load-mode' : 'settings-card',
  });

  if (loadThreadMode) {
    threadCard.append(
      el('div', { className: 'settings-card-title', text: 'Load Thread by ID' }),
      el('div', {
        className: 'settings-card-desc',
        text: 'Paste a previous Thread ID to restore its saved conversation history and switch into that thread.',
      })
    );

    const loadRow = el('div', { className: 'settings-thread-row' });
    const loadInput = el('input', {
      className: 'settings-thread-input settings-load-thread-input',
      id: 'settings-load-thread-input',
      attrs: {
        type: 'text',
        placeholder: 'Paste previous Thread ID...',
        'aria-label': 'Thread ID to load',
        autocomplete: 'off',
        spellcheck: 'false',
      },
    });
    loadInput.value = loadThreadDraft;
    loadInput.disabled = loadThreadPending;
    loadRow.appendChild(loadInput);
    threadCard.appendChild(loadRow);

    const actions = el('div', { className: 'settings-actions' });
    const loadSubmitBtn = el('button', {
      className: 'settings-btn settings-btn-primary',
      text: loadThreadPending ? 'LOADING...' : 'LOAD',
      title: 'Load the entered Thread ID and switch to Chat',
      attrs: { type: 'button', 'data-action': 'submit-load-thread' },
    });
    loadSubmitBtn.disabled = threadBlocked || !loadThreadDraft.trim();

    const cancelLoadBtn = el('button', {
      className: 'settings-btn',
      text: 'CANCEL',
      title: 'Return to active thread controls',
      attrs: { type: 'button', 'data-action': 'cancel-load-thread' },
    });
    cancelLoadBtn.disabled = loadThreadPending;

    actions.append(loadSubmitBtn, cancelLoadBtn);
    threadCard.appendChild(actions);
  } else {
    threadCard.append(
      el('div', { className: 'settings-card-title', text: 'Conversation Thread' }),
      el('div', {
        className: 'settings-card-desc',
        text: 'Start a fresh conversation thread (keeps previous threads intact), load an existing thread by ID, or wipe the active thread context on the server.',
      })
    );

    // Control 3: Current Thread ID (read-only + copy)
    const idRow = el('div', { className: 'settings-thread-row' });
    const idInput = el('input', {
      className: 'settings-thread-input',
      id: 'settings-thread-id',
      attrs: {
        type: 'text',
        readonly: 'true',
        'aria-label': 'Current Thread ID',
      },
    });
    idInput.value = state.threadId;

    const copyBtn = el('button', {
      className: 'settings-btn',
      text: copyFeedback ? 'COPIED' : 'COPY ID',
      attrs: { type: 'button', 'data-action': 'copy-thread-id' },
    });
    idRow.append(idInput, copyBtn);
    threadCard.appendChild(idRow);

    const actions = el('div', { className: 'settings-actions' });
    const newConvBtn = el('button', {
      className: 'settings-btn settings-btn-primary',
      text: 'NEW CONVERSATION',
      title: 'Select a new thread ID and clear the local chat view without deleting old history',
      attrs: { type: 'button', 'data-action': 'new-conversation' },
    });
    newConvBtn.disabled = threadBlocked;

    const loadThreadBtn = el('button', {
      className: 'settings-btn',
      text: 'LOAD THREAD',
      title: 'Restore an existing conversation thread by pasting its Thread ID',
      attrs: { type: 'button', 'data-action': 'enter-load-thread' },
    });
    loadThreadBtn.disabled = threadBlocked;

    const clearCtxBtn = el('button', {
      className: 'settings-btn settings-btn-danger',
      text: 'CLEAR THREAD CONTEXT',
      title: 'Delete saved conversation history for the current thread ID on the server',
      attrs: { type: 'button', 'data-action': 'clear-thread-context' },
    });
    clearCtxBtn.disabled = threadBlocked;

    actions.append(newConvBtn, loadThreadBtn, clearCtxBtn);
    threadCard.appendChild(actions);
  }

  if (threadFeedback) {
    threadCard.appendChild(
      el('div', {
        className: threadFeedbackIsError
          ? 'settings-feedback settings-feedback-error'
          : 'settings-feedback',
        text: threadFeedback,
      })
    );
  }

  // Control 4: Backend Health Check Card
  const healthCard = el('div', { className: 'settings-card' });
  healthCard.append(
    el('div', { className: 'settings-card-title', text: 'Backend Health Check' }),
    el('div', {
      className: 'settings-card-desc',
      text: `Endpoint: ${API_BASE}/health`,
    })
  );

  const healthRow = el('div', { className: 'settings-health-row' });
  const badgeClass =
    healthState.status === 'online'
      ? 'settings-health-badge health-online'
      : healthState.status === 'error'
        ? 'settings-health-badge health-error'
        : 'settings-health-badge';
  const badgeLabel =
    healthState.status === 'online'
      ? `ONLINE${healthState.latencyMs !== null ? ` · ${healthState.latencyMs} MS` : ''}`
      : healthState.status === 'checking'
        ? 'CHECKING...'
        : healthState.status === 'error'
          ? 'UNREACHABLE'
          : 'IDLE';

  healthRow.append(
    el('span', { className: badgeClass, text: badgeLabel }),
    el('button', {
      className: 'settings-btn',
      text: healthState.status === 'checking' ? 'PINGING...' : 'CHECK HEALTH',
      attrs: { type: 'button', 'data-action': 'check-health' },
    })
  );
  healthCard.append(
    healthRow,
    el('div', { className: 'settings-feedback', text: healthState.message })
  );

  grid.append(
    renderPersonalityCard(),
    renderEmailSettingsCard(),
    threadCard,
    healthCard,
    renderVoiceInputCard(),
    renderLlmRouletteCard()
  );
  content.appendChild(grid);
  panelEl.appendChild(content);

  if (prevScrollTop > 0) {
    content.style.scrollBehavior = 'auto';
    content.scrollTop = prevScrollTop;
    void content.scrollTop;
    content.style.scrollBehavior = '';
  }

  if (restoreLoadInputFocus) {
    const nextInput = panelEl.querySelector<HTMLInputElement>('#settings-load-thread-input');
    if (nextInput) {
      nextInput.focus();
      if (prevSelStart !== null && prevSelEnd !== null) {
        nextInput.setSelectionRange(prevSelStart, prevSelEnd);
      }
    }
  }
}

export async function fetchPersonalityPreferences(): Promise<void> {
  state.personality.loading = true;
  state.personality.error = null;
  renderSettingsPanel();
  try {
    const res = await fetch(`${API_BASE}/preferences/personality`, { cache: 'no-store' });
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const data = (await res.json()) as {
      vibe?: string;
      preview_scenario?: string;
      presets?: PersonalityPreset[];
    };
    if (isVibeId(data.vibe)) {
      state.personality.vibe = data.vibe;
    }
    if (typeof data.preview_scenario === 'string') {
      state.personality.previewScenario = data.preview_scenario;
    }
    if (Array.isArray(data.presets)) {
      state.personality.presets = data.presets;
    }
  } catch (err) {
    state.personality.error =
      err instanceof Error
        ? `Failed to load personality presets: ${err.message}`
        : 'Failed to load personality presets.';
  } finally {
    state.personality.loading = false;
    renderSettingsPanel();
    updateChatVibePill();
  }
}

async function selectPersonalityPreset(vibe: VibeId): Promise<void> {
  if (state.personality.saving) return;
  state.personality.saving = true;
  state.personality.error = null;
  state.personality.feedback = null;
  renderSettingsPanel();

  try {
    const res = await fetch(`${API_BASE}/preferences/personality`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ vibe }),
    });
    const payload = (await res.json().catch(() => ({}))) as {
      detail?: string;
      vibe?: string;
      preview_scenario?: string;
      presets?: PersonalityPreset[];
    };
    if (!res.ok) {
      throw new Error(payload.detail || `HTTP ${res.status}`);
    }
    if (isVibeId(payload.vibe)) {
      state.personality.vibe = payload.vibe;
    } else {
      state.personality.vibe = vibe;
    }
    if (typeof payload.preview_scenario === 'string') {
      state.personality.previewScenario = payload.preview_scenario;
    }
    if (Array.isArray(payload.presets)) {
      state.personality.presets = payload.presets;
    }
    // Preserve any active thread-level override (state.threadVibeOverride) intentionally.
    state.briefingDirty = true;
    state.personality.feedback = `Default personality updated to ${getVibeLabel(state.personality.vibe)}.`;
  } catch (err) {
    state.personality.error =
      err instanceof Error
        ? `Failed to update personality: ${err.message}`
        : 'Failed to update personality.';
  } finally {
    state.personality.saving = false;
    renderSettingsPanel();
    updateChatVibePill();
  }
}

export async function runBackendHealthCheck(): Promise<void> {
  healthState.status = 'checking';
  healthState.message = 'Pinging backend health endpoint...';
  renderSettingsPanel();

  const started = performance.now();
  try {
    const res = await fetch(`${API_BASE}/health`);
    const elapsed = Math.round(performance.now() - started);
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const data = (await res.json()) as {
      status?: string;
      timestamp?: string;
      llm_ready?: boolean;
      healthy_chat_models?: number;
    };
    healthState.status = 'online';
    healthState.latencyMs = elapsed;
    const llmSummary =
      typeof data.healthy_chat_models === 'number'
        ? ` · LLM ${data.llm_ready ? 'ready' : 'unconfigured'} (${data.healthy_chat_models} healthy chat models)`
        : '';
    healthState.message = `Status: ${data.status || 'healthy'} (${elapsed} ms)${llmSummary}`;
  } catch (err) {
    const elapsed = Math.round(performance.now() - started);
    healthState.status = 'error';
    healthState.latencyMs = elapsed;
    healthState.message =
      err instanceof Error ? `Check failed: ${err.message}` : 'Backend unreachable.';
  }
  renderSettingsPanel();
  void refreshEmailSettingsStatus();
}

export async function fetchTranscriptionStatus(): Promise<void> {
  sttLoading = true;
  sttError = null;
  renderSettingsPanel();
  try {
    sttStatus = await fetchSttStatus();
  } catch (err) {
    sttError =
      err instanceof Error
        ? `Failed to load transcription status: ${err.message}`
        : 'Failed to load transcription status.';
  } finally {
    sttLoading = false;
    renderSettingsPanel();
  }
}

export async function fetchLlmStatus(): Promise<void> {
  llmLoading = true;
  renderSettingsPanel();
  try {
    const res = await fetch(`${API_BASE}/llm/status`, { cache: 'no-store' });
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    llmStatus = (await res.json()) as LlmStatusSnapshot;
  } catch (err) {
    llmFeedback =
      err instanceof Error ? `Failed to load LLM status: ${err.message}` : 'Failed to load LLM status.';
  } finally {
    llmLoading = false;
    renderSettingsPanel();
  }
}

async function mutateLlmEndpoint(
  url: string,
  method: 'POST' | 'PUT' | 'DELETE',
  bodyObj: unknown,
  successMessage: string
): Promise<void> {
  llmBusy = true;
  llmFeedback = null;
  renderSettingsPanel();
  try {
    const res = await fetch(url, {
      method,
      headers: bodyObj !== undefined ? { 'Content-Type': 'application/json' } : undefined,
      body: bodyObj !== undefined ? JSON.stringify(bodyObj) : undefined,
    });
    const payload = (await res.json().catch(() => ({}))) as {
      detail?: string;
      status?: LlmStatusSnapshot;
    };
    if (!res.ok) {
      throw new Error(payload.detail || `HTTP ${res.status}`);
    }
    if (payload.status) {
      llmStatus = payload.status;
    }
    llmFeedback = successMessage;
  } catch (err) {
    llmFeedback = err instanceof Error ? `Error: ${err.message}` : 'Operation failed.';
  } finally {
    llmBusy = false;
    renderSettingsPanel();
  }
}

async function moveModelInPool(
  pool: 'chat' | 'memory',
  index: number,
  dir: number
): Promise<void> {
  if (llmBusy || !llmStatus) return;
  const current = llmStatus.pools[pool] || [];
  const targetIdx = index + dir;
  if (targetIdx < 0 || targetIdx >= current.length) return;

  const ids = current.map((m) => m.id);
  const [moved] = ids.splice(index, 1);
  ids.splice(targetIdx, 0, moved);

  await mutateLlmEndpoint(
    `${API_BASE}/llm/models/order`,
    'PUT',
    { pool, ordered_ids: ids },
    `Reordered '${pool}' pool priority.`
  );
}

async function copyThreadId(): Promise<void> {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      await navigator.clipboard.writeText(state.threadId);
    } else {
      const input = panelEl?.querySelector<HTMLInputElement>('#settings-thread-id');
      input?.select();
      document.execCommand('copy');
    }
    copyFeedback = true;
    renderSettingsPanel();
    window.setTimeout(() => {
      copyFeedback = false;
      if (state.activeTab === 'settings') renderSettingsPanel();
    }, 1500);
  } catch {
    threadFeedback = 'Unable to copy automatically; select the Thread ID field manually.';
    threadFeedbackIsError = true;
    renderSettingsPanel();
  }
}

function resetLoadThreadUiState(): void {
  loadThreadMode = false;
  loadThreadDraft = '';
  loadThreadPending = false;
  threadFeedback = null;
  threadFeedbackIsError = false;
}

function enterLoadThreadMode(): void {
  if (isThreadSwitchBlocked()) return;
  loadThreadMode = true;
  loadThreadDraft = '';
  threadFeedback = null;
  threadFeedbackIsError = false;
  renderSettingsPanel();
  panelEl?.querySelector<HTMLInputElement>('#settings-load-thread-input')?.focus();
}

function cancelLoadThreadMode(): void {
  if (loadThreadPending) return;
  resetLoadThreadUiState();
  renderSettingsPanel();
  void refreshEmailSettingsStatus();
}

async function submitLoadThread(): Promise<void> {
  if (isThreadSwitchBlocked() || !loadThreadDraft.trim()) return;

  loadThreadPending = true;
  threadFeedback = null;
  threadFeedbackIsError = false;
  renderSettingsPanel();

  try {
    await loadThreadById(loadThreadDraft);
    resetLoadThreadUiState();
    renderSettingsPanel();
    onNavigateToChat?.();
  } catch (err) {
    loadThreadPending = false;
    threadFeedback =
      err instanceof Error && err.message ? err.message : 'Failed to load thread.';
    threadFeedbackIsError = true;
    renderSettingsPanel();
  }
}

export function initSettingsPanel(
  container: HTMLElement,
  switchToChatCallback: () => void
): void {
  panelEl = container;
  onNavigateToChat = switchToChatCallback;

  unbindNewConversationHook?.();
  unbindNewConversationHook = onNewConversation(() => {
    resetLoadThreadUiState();
    if (state.activeTab === 'settings') {
      renderSettingsPanel();
    }
  });

  panelEl.addEventListener('click', (event) => {
    const btn = (event.target as HTMLElement | null)?.closest<HTMLElement>('[data-action]');
    if (!btn) return;
    const action = btn.dataset.action;

    if (action === 'select-vibe') {
      const targetVibe = btn.dataset.vibe;
      if (isVibeId(targetVibe)) {
        void selectPersonalityPreset(targetVibe);
      }
    } else if (action === 'new-conversation') {
      if (isThreadSwitchBlocked()) return;
      resetLoadThreadUiState();
      startNewConversation(() => {
        onNavigateToChat?.();
      });
      renderSettingsPanel();
    } else if (action === 'enter-load-thread') {
      enterLoadThreadMode();
    } else if (action === 'cancel-load-thread') {
      cancelLoadThreadMode();
    } else if (action === 'submit-load-thread') {
      void submitLoadThread();
    } else if (action === 'clear-thread-context') {
      if (isThreadSwitchBlocked()) return;
      void clearCurrentThreadContext()
        .then((cleared) => {
          if (!cleared) return;
          threadFeedback = `Cleared server context for thread '${state.threadId}'.`;
          threadFeedbackIsError = false;
          renderSettingsPanel();
        })
        .catch((err) => {
          threadFeedback =
            err instanceof Error ? `Failed to clear context: ${err.message}` : 'Failed to clear context.';
          threadFeedbackIsError = true;
          renderSettingsPanel();
        });
    } else if (action === 'copy-thread-id') {
      void copyThreadId();
    } else if (action === 'check-health') {
      void runBackendHealthCheck();
    } else if (action === 'llm-refresh') {
      void fetchLlmStatus();
    } else if (action === 'llm-reset-cooldowns') {
      void mutateLlmEndpoint(
        `${API_BASE}/llm/cooldowns/reset`,
        'POST',
        { include_disabled: false },
        'Cleared active cooldowns.'
      );
    } else if (action === 'llm-reload-config') {
      void mutateLlmEndpoint(
        `${API_BASE}/llm/reload`,
        'POST',
        undefined,
        'Reloaded LLM router configuration.'
      );
    } else if (action === 'llm-move-model') {
      const pool = btn.dataset.pool === 'memory' ? 'memory' : 'chat';
      const idx = Number.parseInt(btn.dataset.index || '', 10);
      const dir = Number.parseInt(btn.dataset.dir || '', 10);
      if (Number.isFinite(idx) && Number.isFinite(dir)) {
        void moveModelInPool(pool, idx, dir);
      }
    } else if (action === 'llm-reset-key') {
      const provider = btn.dataset.provider || '';
      const label = btn.dataset.label || '';
      if (provider && label) {
        void mutateLlmEndpoint(
          `${API_BASE}/llm/cooldowns/reset`,
          'POST',
          { provider, key_label: label, include_disabled: true },
          `Re-enabled key '${label}'.`
        );
      }
    } else if (action === 'llm-remove-key') {
      const provider = btn.dataset.provider || '';
      const label = btn.dataset.label || '';
      if (provider && label) {
        void mutateLlmEndpoint(
          `${API_BASE}/llm/keys/${encodeURIComponent(provider)}/${encodeURIComponent(label)}`,
          'DELETE',
          undefined,
          `Removed key '${label}'.`
        );
      }
    } else if (action === 'email-settings-connect') {
      emailSettingsBusy = true;
      renderSettingsPanel();
      void fetchGmailAuthUrl(true)
        .then(({ auth_url }) => {
          window.open(auth_url, '_blank', 'noopener,noreferrer');
          emailSettingsFeedback = 'OAuth window opened. Complete sign-in and revisit Settings.';
        })
        .catch((err: unknown) => {
          emailSettingsFeedback = err instanceof Error ? err.message : 'Failed to start OAuth.';
        })
        .finally(() => {
          emailSettingsBusy = false;
          void refreshEmailSettingsStatus();
        });
    } else if (action === 'email-settings-toggle-pause' && emailSettingsStatus?.account) {
      emailSettingsBusy = true;
      renderSettingsPanel();
      const nextPaused = !emailSettingsStatus.account.monitoring_paused;
      void updateEmailSettings({ monitoring_paused: nextPaused })
        .then(() => {
          emailSettingsFeedback = nextPaused ? 'Email monitoring paused.' : 'Email monitoring resumed.';
        })
        .catch((err: unknown) => {
          emailSettingsFeedback = err instanceof Error ? err.message : 'Update failed.';
        })
        .finally(() => {
          emailSettingsBusy = false;
          void refreshEmailSettingsStatus();
        });
    } else if (
      action === 'email-settings-disconnect-retain' ||
      action === 'email-settings-disconnect-delete'
    ) {
      const retain = action === 'email-settings-disconnect-retain';
      emailSettingsBusy = true;
      renderSettingsPanel();
      void disconnectEmail(retain)
        .then((res) => {
          emailSettingsFeedback = `Disconnected. Email Memory: ${res.memory_action}. Preserved approved tasks: ${res.preserved_tasks}.`;
        })
        .catch((err: unknown) => {
          emailSettingsFeedback = err instanceof Error ? err.message : 'Disconnect failed.';
        })
        .finally(() => {
          emailSettingsBusy = false;
          void refreshEmailSettingsStatus();
        });
    }
  });

  panelEl.addEventListener('input', (event) => {
    const target = event.target as HTMLElement | null;
    if (target?.id !== 'settings-load-thread-input') return;
    const inputEl = target as HTMLInputElement;
    loadThreadDraft = inputEl.value;
    const loadBtn = panelEl?.querySelector<HTMLButtonElement>('[data-action="submit-load-thread"]');
    if (loadBtn) {
      loadBtn.disabled = isThreadSwitchBlocked() || !loadThreadDraft.trim();
    }
  });

  panelEl.addEventListener('keydown', (event: KeyboardEvent) => {
    const target = event.target as HTMLElement | null;
    if (target?.id !== 'settings-load-thread-input') return;
    if (event.key === 'Enter') {
      event.preventDefault();
      if (!isThreadSwitchBlocked() && loadThreadDraft.trim()) {
        void submitLoadThread();
      }
    } else if (event.key === 'Escape') {
      event.preventDefault();
      if (!loadThreadPending) {
        cancelLoadThreadMode();
      }
    }
  });

  panelEl.addEventListener('change', (event) => {
    const target = event.target as HTMLElement | null;
    if (target?.id === 'voice-auto-send-toggle') {
      const inputEl = target as HTMLInputElement;
      setVoiceAutoSend(inputEl.checked);
      return;
    }
    if (target?.id === 'llm-strategy-select' && llmStatus) {
      const selectEl = target as HTMLSelectElement;
      const newStrategy = selectEl.value === 'round_robin' ? 'round_robin' : 'priority';
      const chatIds = (llmStatus.pools.chat || []).map((m) => m.id);
      if (chatIds.length > 0) {
        void mutateLlmEndpoint(
          `${API_BASE}/llm/models/order`,
          'PUT',
          { pool: 'chat', ordered_ids: chatIds, strategy: newStrategy },
          `Routing strategy set to '${newStrategy}'.`
        );
      }
    }
  });

  panelEl.addEventListener('submit', (event) => {
    const form = event.target as HTMLElement | null;
    if (form?.id !== 'llm-add-key-form') return;
    event.preventDefault();

    const providerEl = panelEl?.querySelector<HTMLSelectElement>('#llm-key-provider');
    const secretEl = panelEl?.querySelector<HTMLInputElement>('#llm-key-secret');
    const labelEl = panelEl?.querySelector<HTMLInputElement>('#llm-key-label');
    const groupEl = panelEl?.querySelector<HTMLInputElement>('#llm-key-group');

    const provider = providerEl?.value || 'google';
    const secret = (secretEl?.value || '').trim();
    const keyId = (labelEl?.value || '').trim();
    const quotaGroup = (groupEl?.value || '').trim();

    if (secretEl) secretEl.value = '';
    if (!secret) {
      llmFeedback = 'Enter an API key secret before submitting.';
      renderSettingsPanel();
      return;
    }

    void mutateLlmEndpoint(
      `${API_BASE}/llm/keys`,
      'POST',
      {
        provider,
        secret,
        key_id: keyId || undefined,
        quota_group: quotaGroup || undefined,
      },
      `Added runtime key for '${provider}'.`
    );
  });

  renderSettingsPanel();
  void refreshEmailSettingsStatus();
}
