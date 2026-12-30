// Extracted from server.js so it can be tested. See the comment in server.js (makeTurnSettler).
export const SETTLE_MS = 2500;

export function makeTurnSettler({ hub, queue, log, key, running }) {
  let timer = null;
  const cancel = () => { if (timer) { clearTimeout(timer); timer = null; } };
  const schedule = () => {
    cancel();
    timer = setTimeout(() => {
      timer = null;
      try {
        if (running()) return;                       // another run is already going
        queue?.clearRun?.();                         // nothing is being worked on any more
        const snap = queue?.snapshot?.() || {};
        const waiting = !!(snap.paused || (snap.questions || []).length);
        hub?.send(JSON.stringify({ type: "turn_settled", waiting_for_you: waiting }));
        log?.("turn_settled", key, "-", waiting ? "waiting for the technician" : "done");
      } catch { /* socket gone */ }
    }, SETTLE_MS);
    if (timer.unref) timer.unref();
  };
  return { schedule, cancel };
}

