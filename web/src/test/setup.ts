import { afterEach, beforeEach, vi } from 'vitest';
import { cleanup } from '@testing-library/react';
import '../i18n';

// jsdom has no matchMedia; Mantine and the color-scheme script call it.
Object.defineProperty(window, 'matchMedia', {
  writable: true,
  value: (query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }),
});

// jsdom has no ResizeObserver; Mantine's ScrollArea and FloatingIndicator observe layout size.
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
vi.stubGlobal('ResizeObserver', ResizeObserverStub);

// jsdom has no layout, so it has no scrollIntoView; Mantine's Combobox calls it to keep the active option visible.
Element.prototype.scrollIntoView = function scrollIntoView() {};

/**
 * Controllable EventSource: tests push named events with `EventSourceStub.emit`, the way the server would.
 * Only the `status` event is used by the app; other names are ignored.
 */
export class EventSourceStub {
  static instances: EventSourceStub[] = [];

  static emit(name: string, data: unknown) {
    for (const source of EventSourceStub.instances) {
      source.dispatch(name, data);
    }
  }

  onerror: (() => void) | null = null;
  closed = false;
  private readonly listeners = new Map<string, ((event: MessageEvent) => void)[]>();

  constructor(readonly url: string) {
    EventSourceStub.instances.push(this);
  }

  addEventListener(name: string, listener: (event: MessageEvent) => void) {
    this.listeners.set(name, [...(this.listeners.get(name) ?? []), listener]);
  }

  close() {
    this.closed = true;
  }

  private dispatch(name: string, data: unknown) {
    const payload = typeof data === 'string' ? data : JSON.stringify(data);
    for (const listener of this.listeners.get(name) ?? []) {
      listener({ data: payload } as MessageEvent);
    }
  }
}

beforeEach(() => {
  EventSourceStub.instances = [];
  vi.stubGlobal('EventSource', EventSourceStub);
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.restoreAllMocks();
});
