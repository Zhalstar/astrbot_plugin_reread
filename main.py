from astrbot.api.event import filter
from astrbot.api.star import Context, Star
from astrbot.core import AstrBotConfig
from astrbot.core.message.components import Image, Plain
from astrbot.core.platform import AstrMessageEvent
from astrbot.core.star.filter.event_message_type import EventMessageType

from .core.ban import RereadBanHandler
from .core.config import PluginConfig
from .core.engine import RereadEngine
from .core.state import StateManager

_IMAGE_FINGERPRINT = "reread_image_fingerprint"


class _CaptureImageURL(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        """Capture the image URL before preprocessing replaces it"""
        chain = event.get_messages()
        if len(chain) == 1 and isinstance(image := chain[0], Image):
            url = image.url or image.file
            if url and url.startswith(("http://", "https://")):
                event.set_extra(_IMAGE_FINGERPRINT, f"image:{url}")
        return True


class RereadPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config)
        self.state_mgr = StateManager(self.cfg.window_sizes)
        self.engine = RereadEngine(self.cfg)
        self.ban_handler = RereadBanHandler(self.cfg)

    @filter.custom_filter(_CaptureImageURL)
    @filter.event_message_type(EventMessageType.GROUP_MESSAGE)
    async def reread_handle(self, event: AstrMessageEvent):
        if event.is_at_or_wake_command:
            return

        chain = event.get_messages()
        if len(chain) != 1:
            return

        seg = chain[0]
        seg_type = str(seg.type).split(".")[-1]

        if not self.cfg.is_supported_type(seg_type):
            return

        if isinstance(seg, Plain) and any(
            word in seg.text for word in self.cfg.blocked_words
        ):
            return

        group_id = event.get_group_id()
        send_id = event.get_sender_id()

        if self.cfg.group_whitelist and not self.cfg.is_white_group(group_id):
            return

        state = self.state_mgr.get_state(group_id)
        fingerprint = (
            event.get_extra(_IMAGE_FINGERPRINT) if isinstance(seg, Image) else None
        )

        async with state.lock:
            plan = self.engine.evaluate(
                state, seg_type, send_id, seg, fingerprint=fingerprint
            )

        if not plan:
            return

        if plan.action == "ban":
            await self.ban_handler.handle(event, plan.repeat_count)
            return

        if not plan.output_segment:
            return

        msg = event.chain_result([plan.output_segment])
        if self.cfg.skip_pipeline:
            await event.send(msg)
            event.stop_event()
        else:
            yield msg
