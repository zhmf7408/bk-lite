// @vitest-environment jsdom
import React, { useState } from 'react';
import { act, cleanup, render, renderHook, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import type { CustomChatMessage } from '@/app/opspilot/types/global';
import ToolCallGroup from '../ToolCallGroup';
import { useSSEStream } from '../hooks/useSSEStream';

vi.mock('@/utils/i18n', () => ({
  useTranslation: () => ({
    t: (key: string, fallback?: string, values?: Record<string, unknown>) => {
      const template = fallback || key;
      if (!values) return template;
      return template.replace(/\{(\w+)\}/g, (_, name: string) => String(values[name] ?? ''));
    },
  }),
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const bot: CustomChatMessage = { id: 'bot', role: 'bot', content: '' };

const useHarness = () => {
  const [messages, setMessages] = useState<CustomChatMessage[]>([bot]);
  const stream = useSSEStream({
    token: null,
    useAGUIProtocol: true,
    updateMessages: (updater) => {
      setMessages((prev) => updater(prev));
    },
    setLoading: () => {},
    t: (key: string) => key,
  });
  return { messages, handleSSEStream: stream.handleSSEStream };
};

const answer = '整个实例共 45 个库';
const toolResult = '45 个库，约 2542 张表';

const streamBody = (releaseResult: Promise<void>) => {
  const encoder = new TextEncoder();
  const chunks = [
    [
      `data: ${JSON.stringify({ type: 'TEXT_MESSAGE_CONTENT', delta: answer })}`,
      '',
      `data: ${JSON.stringify({ type: 'TOOL_CALL_START', toolCallId: 'db', toolCallName: 'list_mysql_databases' })}`,
      '',
      '',
    ].join('\n'),
    [
      `data: ${JSON.stringify({ type: 'TOOL_CALL_ARGS', toolCallId: 'db', delta: '{}' })}`,
      '',
      `data: ${JSON.stringify({ type: 'TOOL_CALL_RESULT', toolCallId: 'db', content: toolResult })}`,
      '',
      'data: {"type":"TEXT_MESSAGE_END"}',
      '',
      'data: {"type":"RUN_FINISHED"}',
      '',
      '',
    ].join('\n'),
  ];
  let sent = 0;
  return new ReadableStream({
    async pull(controller) {
      if (sent >= chunks.length) {
        controller.close();
        return;
      }
      if (sent > 0) {
        await releaseResult;
      }
      controller.enqueue(encoder.encode(chunks[sent]));
      sent += 1;
    },
  });
};

it('shows a finished tool as completed after the answer is already on screen', async () => {
  let releaseResult: () => void = () => {};
  const resultReady = new Promise<void>((resolve) => {
    releaseResult = resolve;
  });
  vi.stubGlobal('fetch', vi.fn(async () => new Response(streamBody(resultReady), {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream' },
  })));

  const { result } = renderHook(() => useHarness());
  let finished: Promise<void> = Promise.resolve();
  act(() => {
    finished = result.current.handleSSEStream('/chat', {}, bot);
  });

  await waitFor(() => {
    expect(result.current.messages[0].content).toContain(answer);
    expect(result.current.messages[0].toolCalls?.[0]).toMatchObject({
      name: 'list_mysql_databases',
      status: 'calling',
    });
  });

  await act(async () => {
    releaseResult();
    await finished;
  });

  await waitFor(() => {
    expect(result.current.messages[0].toolCalls?.[0]).toMatchObject({
      name: 'list_mysql_databases',
      status: 'completed',
      result: toolResult,
    });
  });
  expect(result.current.messages[0].content).toContain(answer);
  expect(result.current.messages[0].isStreamingTools).toBe(false);

  const view = render(<ToolCallGroup toolCalls={result.current.messages[0].toolCalls || []} />);
  expect(view.queryByText('chat.toolCall.running')).toBeNull();
  expect(view.getAllByText('✓').length).toBeGreaterThan(0);
});
