"""The newest released Claude model of a line, for programs that call the API.

A Claude API model id names one fixed release, and no id means "the latest".
(The Claude Code command line has such names, ``opus`` or ``sonnet``; use them
there.) ``LatestModel`` reads the API's model list, which gives each model's
line and release date, and moves to a newer release once that release has
answered a request of the caller's own form. A release that refuses the form,
or a list that cannot be read, leaves the program on the model it has, with
the failure in its log.
"""
import logging
import time

logger = logging.getLogger(__name__)

RECHECK_S = 6 * 3600


class LatestModel:
    """``id`` is the model to call now; ``await refresh()`` before a
    conversation brings it up to date. ``start`` is the id used until the list
    has been read, ``form`` what the caller's own requests always carry."""

    def __init__(self, client, line, start, **form):
        self.client, self.line, self.id, self.form = client, line, start, form
        self._next_check = 0.0

    async def refresh(self):
        if time.monotonic() < self._next_check:
            return self.id
        self._next_check = time.monotonic() + RECHECK_S
        try:
            newest = await self._newest()
            if newest and newest != self.id:
                await self.client.beta.messages.create(
                    model=newest, max_tokens=2000,
                    messages=[{"role": "user", "content": "Reply with the word ok."}],
                    **self.form)
                logger.info("model: %s, was %s", newest, self.id)
                self.id = newest
        except Exception:
            logger.exception("newest %s model not taken; staying on %s", self.line, self.id)
        return self.id

    async def _newest(self):
        models = [m async for m in self.client.models.list(limit=100)
                  if getattr(m, 'line', None) == self.line
                  and getattr(m, 'lifecycle', 'active') == 'active']
        if not models:
            raise LookupError(f'the model list names no active {self.line} model')
        return max(models, key=lambda m: m.created_at).id
