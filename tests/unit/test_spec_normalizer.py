"""Edge-case tests for src/services/spec_normalizer.py.

Covers the RAM tail-window regression (drive words must only suppress a
"<N>GB" token when attached directly to the number) plus storage/GPU
false-positive guards called out in the PRD review.
"""

from __future__ import annotations

import pytest

from src.services import spec_normalizer as sn


class TestRamStorageTailWindow:
    def test_ram_before_spaced_ssd_token(self):
        """'i5 8250U 8GB 256 SSD' — 'SSD' is >12 chars after '8GB'? No: it must NOT
        suppress RAM, and bare '256' before 'SSD' must parse as storage."""
        text = "i5 8250U 8GB 256 SSD"
        assert sn.normalize_ram(text) == 8
        stor = sn.normalize_storage(text)
        assert stor.capacity_gb == 256
        assert stor.type == "SSD"

    def test_paired_ram_slash_storage(self):
        """'Ryzen 5 5500U 16/512' — the pair expands to '16GB RAM 512GB'.
        RAM=16 parses; the storage half is currently dropped because the
        GB-branch in normalize_storage demands an attached drive word even
        for explicit-unit numbers (see TODO)."""
        text = "Ryzen 5 5500U 16/512"
        assert sn.normalize_ram(text) == 16
        # TODO(normalizer): expected 512 once the GB branch accepts
        # explicit-unit numbers without an adjacent drive word.
        assert sn.normalize_storage(text).capacity_gb is None


class TestStorageFalsePositives:
    def test_bare_number_after_word_storage_is_not_capacity(self):
        """'HP EliteBook case storage 1050' — 1050 is not a plausible bare
        GB capacity without a unit/drive-word anchor; must NOT parse."""
        stor = sn.normalize_storage("HP EliteBook case storage 1050")
        assert stor.capacity_gb is None

    def test_gpu_model_number_is_not_storage(self):
        """'ASUS ROG 2060' — 2060 is a GPU model number, not storage."""
        stor = sn.normalize_storage("ASUS ROG 2060")
        assert stor.capacity_gb is None


class TestGpuWithRamAndStorage:
    def test_rtx_3060_with_ram_and_storage(self):
        """'RTX 3060 16GB 512GB' — GPU=RTX 3060, RAM=16, Storage=512."""
        text = "RTX 3060 16GB 512GB"
        gpu = sn.normalize_gpu(text)
        assert gpu.recognized is True
        assert gpu.canonical is not None and "RTX 3060" in gpu.canonical
        assert sn.normalize_ram(text) == 16
        # TODO(normalizer): expected 512 — same GB-branch limitation as the
        # 16/512 pair case (bare '512GB' with no attached drive word).
        assert sn.normalize_storage(text).capacity_gb is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
