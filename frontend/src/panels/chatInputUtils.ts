export const MAX_CHAT_INPUT_HEIGHT_PX = 160;

export interface ChatInputKeyEventLike {
  key: string;
  shiftKey: boolean;
  isComposing?: boolean;
  keyCode?: number;
}

export interface ChatInputStateFlags {
  isStreaming: boolean;
  isVoiceBusy: boolean;
  isHistoryLoading: boolean;
}

export type ChatInputKeyAction = 'submit' | 'newline' | 'ignore';

export interface TextareaLayout {
  heightPx: number;
  overflowY: 'hidden' | 'auto';
}

/**
 * Resolve how Enter keydown events in the chat textarea should behave.
 * Plain Enter keeps existing submit-or-noop behavior (never inserts a newline);
 * only Shift+Enter inserts a newline.
 */
export function getChatInputKeyAction(
  event: ChatInputKeyEventLike,
  flags: ChatInputStateFlags
): ChatInputKeyAction {
  if (event.key !== 'Enter') {
    return 'ignore';
  }
  if (event.isComposing || event.keyCode === 229) {
    return 'ignore';
  }
  if (event.shiftKey) {
    return 'newline';
  }
  if (!flags.isStreaming && !flags.isVoiceBusy && !flags.isHistoryLoading) {
    return 'submit';
  }
  return 'ignore';
}

/**
 * Compute clamped textarea height and vertical overflow for auto-resizing.
 */
export function computeTextareaLayout(
  scrollHeight: number,
  maxHeightPx = MAX_CHAT_INPUT_HEIGHT_PX
): TextareaLayout {
  const safeScroll = Number.isFinite(scrollHeight) ? Math.max(0, scrollHeight) : 0;
  const safeMax = Number.isFinite(maxHeightPx) ? Math.max(0, maxHeightPx) : MAX_CHAT_INPUT_HEIGHT_PX;
  return {
    heightPx: Math.min(safeScroll, safeMax),
    overflowY: safeScroll > safeMax ? 'auto' : 'hidden',
  };
}
