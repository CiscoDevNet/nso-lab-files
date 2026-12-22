"""Deadline and readiness transitions, independent of NSO transport."""


def advance(state, ready, deadline_ms, now_ms, device=None, signal=None):
    ready = dict(ready)
    if state == 'FAILED':
        return state, ready, None
    if state == 'PROVISIONING' and now_ms >= deadline_ms:
        missing = ', '.join(sorted(name for name, value in ready.items() if not value))
        return 'FAILED', ready, 'Activation deadline expired; missing: ' + missing
    if device is not None and signal is not None:
        ready[device] = signal == 'ESTABLISHED'
        if state == 'ACTIVE' and not ready[device]:
            return 'FAILED', ready, f'{device} reported {signal} after activation'
    if ready and all(ready.values()):
        state = 'ACTIVE'
    return state, ready, None
