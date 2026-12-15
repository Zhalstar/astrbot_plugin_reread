from __future__ import annotations

import asyncio
import hashlib
import os
import random
import stat
from dataclasses import dataclass

from astrbot.api import logger
from astrbot.core.message.components import BaseMessageComponent, Face, Image, Plain

from .config import PluginConfig
from .state import GroupState, MsgRecord

IMAGE_SAMPLE_BYTES = 4096


@dataclass(slots=True)
class ActionPlan:
    repeat_count: int
    action: str
    output_segment: BaseMessageComponent | None = None


@dataclass(slots=True, frozen=True)
class Fingerprint:
    key: str
    ref: str | None = None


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
    def _make_image_fingerprint(seg: Image) -> Fingerprint:
        # AstrBot 4.30 预处理会把图片落到每条消息独立的临时路径；
        # 先用文件大小做零读取的弱指纹，只有出现同尺寸候选时才抽样读文件。
        for ref in (seg.path, seg.file, seg.url):
            if not ref:
                continue
            try:
                info = os.stat(ref)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            return Fingerprint(f"image:size:{info.st_size}", ref)

        key = seg.file or seg.url or seg.path
        return Fingerprint(f"image:{key}")

    @staticmethod
    def _sample_image_digest(ref: str) -> str:
        try:
            with open(ref, "rb") as handle:
                size = os.fstat(handle.fileno()).st_size
                if size <= IMAGE_SAMPLE_BYTES * 2:
                    sample = handle.read()
                else:
                    head = handle.read(IMAGE_SAMPLE_BYTES)
                    handle.seek(-IMAGE_SAMPLE_BYTES, os.SEEK_END)
                    sample = head + handle.read(IMAGE_SAMPLE_BYTES)
            digest = hashlib.md5()
            digest.update(size.to_bytes(8, "big"))
            digest.update(sample)
            return f"image:md5:{digest.hexdigest()}"
        except ValueError:
            return f"image:{ref}"
        except OSError:
            return f"image:{ref}"

    def make_fingerprint(self, seg: BaseMessageComponent) -> Fingerprint:
        if isinstance(seg, Plain):
            return Fingerprint(f"text:{seg.text}")

        if isinstance(seg, Image):
            return self._make_image_fingerprint(seg)

        if isinstance(seg, Face):
            return Fingerprint(f"face:{seg.id}")

        return Fingerprint(f"unknown:{seg.type}")

    async def _verify_image_tail(self, records: list[MsgRecord]) -> str | None:
        digests = []
        for record in records:
            digest = record.get("digest")
            if digest is None:
                ref = record.get("ref")
                if not ref:
                    return None
                digest = await asyncio.to_thread(self._sample_image_digest, ref)
                record["digest"] = digest
            digests.append(digest)
        if len(set(digests)) != 1:
            return None
        return digests[0]

    async def evaluate(
        self,
        state: GroupState,
        seg_type: str,
        send_id: str,
        seg: BaseMessageComponent,
        fingerprint: Fingerprint,
        message_id: str | None = None,
    ) -> ActionPlan | None:
        if state.is_duplicate_message(message_id):
            return None
        state.mark_message_seen(message_id)

        state.clear_if_same_sender(seg_type, send_id, self.cfg.need_different)
        state.push_message(seg_type, send_id, fingerprint.key, fingerprint.ref)

        reread_threshold = self.cfg.get_threshold(seg_type)
        weak_fingerprint = state.get_uniform_tail_fingerprint(
            seg_type, reread_threshold
        )
        if not weak_fingerprint:
            return None

        reread_fingerprint = weak_fingerprint
        if seg_type == "Image" and weak_fingerprint.startswith("image:size:"):
            records = list(state.get_messages(seg_type))[-reread_threshold:]
            reread_fingerprint = await self._verify_image_tail(records)
            if not reread_fingerprint:
                return None

        if state.is_same_as_last_action(reread_fingerprint):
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
