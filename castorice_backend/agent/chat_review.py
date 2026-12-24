"""Short-lived layout channel. Only the Hub-owned window can produce decisions."""

from __future__ import annotations

import secrets
import threading
import time
from typing import Literal

from pydantic import Field, model_validator

from .md_protocol import StrictBody

# Physical pixels relative to the verified HWND client origin. The scale
# affects the artwork and requested height only, never coordinate conversion.
LEASE = 0.85
SETTLE = 0.25
HEIGHT = 100
WIDTH = 296
MAX_WIDTH = 470


class Rect(StrictBody):
    x: int = Field(ge=-65536, le=65536)
    y: int = Field(ge=-65536, le=65536)
    width: int = Field(gt=0, le=32768)
    height: int = Field(gt=0, le=32768)


class Layout(StrictBody):
    step_id: str = Field(min_length=1, max_length=512)
    seq: int = Field(ge=1, le=2**53 - 1)
    visible: bool
    slot: Rect | None = None
    viewport: Rect | None = None
    scale: float = Field(default=1, ge=0.75, le=4, allow_inf_nan=False)
    theme: Literal['dark', 'light'] = 'dark'

    @model_validator(mode='after')
    def geometry(self):
        if self.visible and not (self.slot and self.viewport):
            raise ValueError('Visible layouts require slot and viewport')
        return self


def placement(layout, client, height):
    """Show only complete cards. Never move a clipped approve button into view."""
    if not layout or not layout.visible:
        return None, 'hidden'
    r, v, scale = layout.slot, layout.viewport, layout.scale
    left, top, cw, ch = client
    width = min(r.width, round(MAX_WIDTH * scale))
    pixels = round(height * scale)
    if width < round(WIDTH * scale) or r.height < pixels:
        return None, 'needs_space'
    if (
        r.x < max(0, v.x)
        or r.y < max(0, v.y)
        or r.x + width > min(cw, v.x + v.width)
        or r.y + pixels > min(ch, v.y + v.height)
    ):
        return None, 'clipped'
    return (left + r.x, top + r.y, width, pixels), 'visible'


class Slot:
    def __init__(self, step, window, targets, footer, remember, provisional=False, clock=time.monotonic, *, cloud=None, action=None):
        self.ref = secrets.token_hex(16)
        self.step = step
        self.window = window
        self.session_key = None
        self.tool_grant = ''
        self.history_rounds = 0
        self.history_budget = 0
        self.cloud = cloud
        self.action = action
        self.targets = () if cloud else tuple(targets)
        self.footer = footer
        self.remember = remember and len(self.targets) == 1
        self.provisional = provisional
        self.clock = clock
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.layout = None
        self.seq = self.epoch = 0
        self.expires = 0.0
        self.state = 'waiting_layout'
        self.requires_target = len(self.targets)>1 or bool(action and self.targets)
        self.expanded = bool(action and action[1]=='run_host_code')
        self.height = HEIGHT + (28 if cloud or action else 0) + (116 if self.requires_target else 0) + (114 if self.expanded else 0)
        self.committed = None
        self.last_frame = None
        self.failure = None

    def update(self, layout):
        with self.lock:
            if (
                self.stop.is_set()
                or self.committed is not None
                or layout.seq <= self.seq
                or layout.step_id != self.step
            ):
                return None
            now = self.clock()
            previous = self.layout
            if (
                not previous
                or self.expires <= now
                or (previous.visible, previous.slot, previous.viewport, previous.theme, previous.scale)
                != (layout.visible, layout.slot, layout.viewport, layout.theme, layout.scale)
            ):
                self.epoch += 1
                self.state = 'settling' if layout.visible else 'hidden'
            # An explicit hide is a valid first layout (the user changed chats).
            self.last_frame = now
            self.layout, self.seq = layout, layout.seq
            self.expires = now + LEASE
            return dict(
                seq=self.seq,
                state=self.state,
                height_dip=self.height,
                min_width_dip=WIDTH,
                heartbeat_ms=250,
                expires_ms=round(LEASE * 1000),
            )

    def snapshot(self):
        with self.lock:
            if self.stop.is_set() or self.committed is not None:
                return self.epoch, None
            if self.expires <= self.clock():
                if self.layout:
                    self.state = 'stale'
                return self.epoch, None
            return self.epoch, self.layout

    def report(self, epoch, state, height):
        with self.lock:
            if epoch == self.epoch and self.committed is None:
                self.state, self.height = state, height

    def commit(self, epoch, answer):
        # Called by the native input thread only. No HTTP method accepts a choice.
        with self.lock:
            if (
                self.stop.is_set()
                or self.committed is not None
                or self.epoch != epoch
                or self.expires <= self.clock()
                or self.state != 'visible'
                or not self.layout
                or not self.layout.visible
            ):
                return False
            mode, index = answer
            if mode=='session':
                if not self.cloud or not self.session_key:
                    return False
            elif mode not in ('once', 'always', 'deny') or mode == 'always' and not self.remember:
                return False
            if mode != 'deny' and self.requires_target:
                if type(index) is not int or not 0 <= index < len(self.targets):
                    return False
            elif index is not None:
                return False
            self.committed = answer
            return True


class Controls:
    """Per-approval view state. A scope selection is deliberately not an approval."""

    def __init__(self, slot):
        self.slot = slot
        self.index = None
        self.page = 0
        self.detail = slot.expanded
        self.wrap_cache = None
        self.menu = False
        self.always = bool(slot.session_key)
        self.pressed = None
        self.ready_at = float('inf')
        self.generation = 0

    @property
    def height(self):
        return (
            HEIGHT
            + (28 if self.slot.cloud or self.slot.action else 0) + (116 if self.slot.requires_target else 0)
            + (114 if self.detail else 84 if self.menu else 0)
        )

    def reset_input(self, now):
        self.pressed = None
        self.generation += 1
        self.ready_at = now + SETTLE

    def down(self, action, now):
        self.pressed = (action, self.generation) if action and now >= self.ready_at else None

    def up(self, action, now):
        down, self.pressed = self.pressed, None
        if not action or down != (action, self.generation) or now < self.ready_at:
            return None
        if action in ('close', 'deny'):
            return 'deny', None
        if action == 'approve' and not self.menu:
            if self.slot.requires_target and self.index is None:
                return None
            return (('session' if self.slot.session_key else 'always') if self.always else 'once'), self.index
        if action == 'detail':
            self.detail, self.menu, self.page = not self.detail, False, 0
        elif action == 'menu' and (self.slot.remember or self.slot.session_key):
            self.menu, self.detail = not self.menu, False
        elif action in ('once', 'always') and self.menu and (self.slot.remember or self.slot.session_key):
            self.always, self.menu = action == 'always', False
        elif action.startswith('candidate:'):
            i = int(action.split(':')[1])
            if self.slot.requires_target and i in range(len(self.slot.targets)):
                self.index, self.detail, self.page = i, False, 0
        elif action in ('next', 'prev'):
            self.page = max(0, self.page + (1 if action == 'next' else -1))
        self.reset_input(now)
        return None
