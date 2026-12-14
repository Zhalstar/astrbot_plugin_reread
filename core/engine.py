from __future__ import annotations

import asyncio
import hashlib
import os
import random
from dataclasses import dataclass

from astrbot.api import logger
from astrbot.core.message.components import BaseMessageComponent, Face, Image, Plain

from .config import PluginConfig
from .state import GroupState


@dataclass(slots=True)
class ActionPlan:
    repeat_count: int
    action: str
    output_segment: BaseMessageComponent | None = None


class RereadEngine:
    ACTIONS = ("follow", "interrupt", "ban")

    def __init__(self, cfg: PluginConfig):
        self.cfg = cfg
        pool = []
        for action in self.ACTIONS:
            weight = cfg.weight_of(action)
            if weight > 0:
                pool.append((action, weight))

        self._actions, self._weights = zip(*pool) if pool else ((), ())
        if not self._actions:
            logger.warning(
                "[reread] all action weights are 0, reread actions are disabled"
            )

    @staticmethod
    def _make_image_fingerprint(seg: Image) -> str:
        # AstrBot 4.30 预处理会把图片落到每条消息独立的临时路径；
        # 路径不能代表图片内容，优先对本地图片内容取 MD5。
        for ref in (seg.path, seg.file, seg.url):
            if not ref or not os.path.isfile(ref):
                continue
            try:
                digest = hashlib.md5()
                with open(ref, "rb") as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        digest.update(chunk)
                return f"image:md5:{digest.hexdigest()}"
            except ValueError:
                break
            except OSError:
                continue

        key = seg.file or seg.url or seg.path
        return f"image:{key}"

    async def make_fingerprint(self, seg: BaseMessageComponent) -> str:
        if isinstance(seg, Plain):
            return f"text:{seg.text}"

        if isinstance(seg, Image):
            return await asyncio.to_thread(self._make_image_fingerprint, seg)

        if isinstance(seg, Face):
            return f"face:{seg.id}"

        return f"unknown:{seg.type}"

    def evaluate(
        self,
        state: GroupState,
        seg_type: str,
        send_id: str,
        seg: BaseMessageComponent,
        fingerprint: str,
        message_id: str | None = None,
    ) -> ActionPlan | None:
        if state.is_duplicate_message(message_id):
            return None
        state.mark_message_seen(message_id)

        state.clear_if_same_sender(seg_type, send_id, self.cfg.need_different)
        state.push_message(seg_type, send_id, fingerprint)

        reread_threshold = self.cfg.get_threshold(seg_type)
        reread_fingerprint = state.get_uniform_tail_fingerprint(
            seg_type, reread_threshold
        )
        if not reread_fingerprint or state.is_same_as_last_action(reread_fingerprint):
            return None

        if not self.cfg.should_reread():
            return None

        if not self._actions:
            return None

        state.mark_handled(reread_fingerprint)
        action = random.choices(self._actions, self._weights, k=1)[0]
        if action == "ban":
            return ActionPlan(repeat_count=reread_threshold, action=action)

        output_segment = (
            Plain(self.cfg.interrupt.text) if action == "interrupt" else seg
        )
        return ActionPlan(
            repeat_count=reread_threshold,
            action=action,
            output_segment=output_segment,
        )
