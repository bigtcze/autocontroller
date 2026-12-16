/** EventSource stub: the live stream is not needed for these tests; polling covers the data. */
export class EventSourceStub {
  onerror: (() => void) | null = null;
  addEventListener() {}
  close() {}
}
