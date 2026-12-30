import { describe, expect, it } from 'vitest';
import type { StatusResponse } from './client';
import { startupView } from './applyState';

// Every record status x apply wait x apply unit state, with every service not ready. A `starting` view must carry a
// bound: the record is `applying` or `applied` inside its window, or the apply unit is running with a wait the server
// still reports. A failed record that is not being retried must never be `starting`.

const RECORDS = ['none', 'applying', 'applied', 'failed'] as const;
const WAITS = ['pending', 'expired', null] as const;
const UNITS = ['activating', 'inactive', 'unknown'] as const;
// The runtime service: running but not live, stopped, or failed. Every case has a not-ready required service.
const RUNTIMES = ['active-not-live', 'inactive', 'failed'] as const;

function snapshot(record: string, wait: string | null, unit: string, runtime: string): StatusResponse {
  const apply = {
    record: record === 'none' ? null : { status: record, message: `${record} message`, at: 't' },
    unit: unit === 'unknown' ? {} : { state: unit },
    wait,
  };
  return {
    version: '1',
    controller: { running: false, health: 'unknown', unit: { state: 'inactive' } },
    runtime: { live: false, health: 'unknown', unit: { state: runtime === 'active-not-live' ? 'active' : runtime } },
    web: { unit: { state: 'active' } },
    drain: { requested: false },
    pending: { config: false, roles: false, providers: false },
    apply,
    projects: {},
  } as unknown as StatusResponse;
}

describe('startupView walk: no starting without a bound (#288 review, item 1 and 2)', () => {
  for (const record of RECORDS) {
    for (const wait of WAITS) {
      for (const unit of UNITS) {
       for (const runtime of RUNTIMES) {
        it(`record=${record} wait=${wait} unit=${unit} runtime=${runtime}`, () => {
          const view = startupView(snapshot(record, wait, unit, runtime), 'unknown');
          if (view.kind !== 'starting') {
            return;
          }
          // `starting` is allowed only inside a bound: a recorded `applying`/`applied` inside its wait, or the apply
          // unit running with the server still reporting a wait.
          const bounded = wait === 'pending' && (record === 'applying' || record === 'applied')
            || (unit === 'activating' && wait !== null);
          expect(bounded, `unbounded starting for record=${record} wait=${wait} unit=${unit} runtime=${runtime}`).toBe(true);
        });
       }
      }
    }
  }

  it('a failed record with a not-ready service is a failure, not starting (AC4)', () => {
    const view = startupView(snapshot('failed', null, 'inactive', 'active-not-live'), 'unknown');
    expect(view.kind).toBe('failed');
  });

  it('an applying record past its bound with the unit inactive is not a wait', () => {
    const view = startupView(snapshot('applying', 'expired', 'inactive', 'active-not-live'), 'unknown');
    expect(view.kind).not.toBe('starting');
  });
});
