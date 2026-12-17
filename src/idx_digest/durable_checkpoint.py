from __future__ import annotations

from dataclasses import dataclass, field

from .sources.idx_website import IDX_WEBSITE_EXTERNAL_ID_PREFIX, IdxWebsiteCheckpoint


@dataclass
class MemoryCheckpointStore:
    """Checkpoint store used to bridge an ephemeral runner to Synapse state.

    The source can keep its existing load/save contract. `save()` only captures
    the post-processing checkpoint in memory; the CLI persists it through the
    authenticated Synapse source-state API after processing succeeds.
    """

    initial: IdxWebsiteCheckpoint
    saved: IdxWebsiteCheckpoint | None = None

    def load(self) -> IdxWebsiteCheckpoint:
        return self.initial

    def save(self, checkpoint: IdxWebsiteCheckpoint) -> None:
        self.saved = checkpoint


@dataclass
class SelectiveMemoryCheckpointStore(MemoryCheckpointStore):
    """Keep only source IDs whose Synapse processing reached READY.

    The IDX source stages attachments before the source-neutral runner performs
    extraction and AI analysis. On a partially failed run the source therefore
    knows more staged IDs than are safe to checkpoint. This store receives a
    live set populated by the Synapse client only for disclosures already READY
    or whose analysis commit succeeded. Only those IDs are added to ``seen_ids``,
    so any unresolved disclosure is rediscovered on the next run. The time
    watermark still advances to the newest observed announcement: with ids held
    out of ``seen_ids`` the unresolved ones stay discoverable regardless, and the
    overlap window re-covers them.
    """

    eligible_external_ids: set[str] = field(default_factory=set)
    external_id_prefix: str = IDX_WEBSITE_EXTERNAL_ID_PREFIX

    def save(self, checkpoint: IdxWebsiteCheckpoint) -> None:
        initial_ids = list(self.initial.seen_ids)
        initial_seen = set(initial_ids)
        new_raw_ids = [item for item in checkpoint.seen_ids if item not in initial_seen]
        eligible_raw_ids = {
            item[len(self.external_id_prefix) :]
            for item in self.eligible_external_ids
            if item.startswith(self.external_id_prefix) and len(item) > len(self.external_id_prefix)
        }
        completed_new_ids = [item for item in new_raw_ids if item in eligible_raw_ids]
        merged_seen = list(dict.fromkeys([*initial_ids, *completed_new_ids]))
        # Advance the watermark even when some new ids are unresolved: the
        # unresolved ids are held out of ``seen_ids`` so the next run rediscovers
        # them, and the incremental overlap window re-covers their time range.
        latest_announced_at = (
            checkpoint.latest_announced_at
            if checkpoint.latest_announced_at is not None
            else self.initial.latest_announced_at
        )
        self.saved = IdxWebsiteCheckpoint(tuple(merged_seen[-1000:]), latest_announced_at)
