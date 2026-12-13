"""Adapter from the R8 feedback mixer to a DGHub plugin layer."""

import time

from native_output import _FeedbackBridge, _MockSender


class _DGHubMixerSender(_MockSender):
    def __init__(self, config, gateway, clock):
        super().__init__(config, clock)
        self.gateway = gateway
        self.token = None

    def pairing_token(self):
        return self.gateway.pairing_token()

    def send_action(self, *args, pair_token=None, **values):
        if pair_token is None or pair_token != self.pairing_token():
            return {"dispatched": False, "error": "DGHub 连接或设置已变更"}
        self.token = pair_token
        return super().send_action(*args, pair_token=pair_token, **values)

    def update_continuous(self, *, pair_token=None, **values):
        if pair_token is None or pair_token != self.pairing_token():
            return {"dispatched": False, "error": "DGHub 连接或设置已变更"}
        self.token = pair_token
        return super().update_continuous(pair_token=pair_token, **values)

    def stop_output(self):
        self.gateway.clear(self.token)
        self.token = None
        super().stop_output()

    def ui_output_snapshot(self):
        return {"connected": self.gateway.paired}


class DGHubFeedbackBridge(_FeedbackBridge):
    def __init__(self, config, gateway, *, clock=None):
        clock = clock or time.monotonic
        super().__init__(config, sender=_DGHubMixerSender(config, gateway, clock),
                         clock=clock, mode="dghub")

    def flush(self):
        """Offer the current mixed result, including pulse expiry between native frames."""
        with self._lock:
            now = self._clock()
            if self._check_output(now) and self._sender.token is not None:
                self._sender.gateway.publish(self._armed_pair, self.outputs(now))