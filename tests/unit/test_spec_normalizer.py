"""Edge-case tests for src/services/spec_normalizer.py.

Covers the RAM tail-window regression (drive words must only suppress a
"<N>GB" token when attached directly to the number) plus storage/GPU
false-positive guards called out in the PRD review.
"""

from __future__ import annotations

from datetime import datetime, timezone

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
        """'Ryzen 5 5500U 16/512' — the OLX pair shorthand expands to
        '16GB RAM 512GB SSD'; RAM=16 and Storage=512 must both parse."""
        text = "Ryzen 5 5500U 16/512"
        assert sn.normalize_ram(text) == 16
        stor = sn.normalize_storage(text)
        assert stor.capacity_gb == 512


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
        # The bare '512GB' (no attached drive word) is accepted as storage
        # because it is a plausible disk size corroborated by the smaller
        # RAM-sized token '16GB'.
        assert sn.normalize_storage(text).capacity_gb == 512


class TestCpuNames:
    """Spellings taken from real olx.ba titles."""

    @pytest.mark.parametrize(
        ("text", "expected", "generation"),
        [
            ("Laptop HP Probook 450 G7 i3-10110U/12GB/256GB", "Intel Core i3-10110U", 10),
            ("LAPTOP LENOVO L14 G2 CORE i5 1135 G7 16 256SSD", "Intel Core i5-1135G7", 11),
            ("Core i5-13420H 16GB DDR5 SSD", "Intel Core i5-13420H", 13),
            ("i5 1240p", "Intel Core i5-1240P", 12),
            ("Dell XPS i7-4600U", "Intel Core i7-4600U", 4),
            ("RYZEN 5 7520U 16GB DDR5", "AMD Ryzen 5 7520U", 7),
            ("Ryzen 5 PRO 4650U 16 GB", "AMD Ryzen 5 4650U", 4),
            ("Asus VivoBook Ryzen 7520U 15.6", "AMD Ryzen 5 7520U", 7),
            ("R5 7535HS; 16GB/512GB", "AMD Ryzen 5 7535HS", 7),
            ("r5 5500u", "AMD Ryzen 5 5500U", 5),
            ("Ryzen AI 9 HX 370", "AMD Ryzen AI 9 HX 370", 3),
            ("Lenovo Ultra 7 155H 32GB", "Intel Core Ultra 7 155H", 1),
            ("Core 5 120U 16GB", "Intel Core 5 120U", 1),
            ("Macbook Air M1 8GB", "Apple M1", 1),
            ("MacBook Pro M3 Pro 18GB", "Apple M3 Pro", 3),
            ("Dell Vostro 15 5510 | i5 11. gen", "Intel Core i5 11th Gen", 11),
            ("Thinkbook G2 i5-11th,8G ddr4", "Intel Core i5 11th Gen", 11),
            ("HP Elitebook 840 G7 Core i5 10th gen.", "Intel Core i5 10th Gen", 10),
            ("Acer Aspire Ryzen 5 16GB 1TB", "AMD Ryzen 5", None),
            ("ASUS S14 Ultra 5 16GB 1TB", "Intel Core Ultra 5", None),
        ],
    )
    def test_real_titles(self, text, expected, generation):
        cpu = sn.normalize_cpu(text)
        assert cpu.recognized is True
        assert cpu.canonical == expected
        assert cpu.generation == generation

    @pytest.mark.parametrize(
        "text",
        [
            "Lenovo 512GB M2 SSD",
            "Intel HD Graphics 620",
            "AMD Radeon RX 6600M",
            "Samsung Radeon R5 M330 2GB",
            "Dell Latitude 7490",
        ],
    )
    def test_not_a_cpu(self, text):
        assert sn.normalize_cpu(text).canonical is None

    @pytest.mark.parametrize("text", ["i5 2019 godina", "i7 512GB SSD", "Ryzen 7 250GB SSD"])
    def test_other_numbers_are_not_the_model(self, text):
        assert sn.normalize_cpu(text).model is None


class TestGpuNames:
    @pytest.mark.parametrize(
        ("text", "expected", "dedicated"),
        [
            ("Gaming laptop RTX3050", "NVIDIA GeForce RTX 3050 Laptop", True),
            ("rtx 3050", "NVIDIA GeForce RTX 3050 Laptop", True),
            ("RTX 3080 TI 16GB 4K", "NVIDIA GeForce RTX 3080 Ti Laptop", True),
            ("ThinkPad P15; RTX A3000", "NVIDIA RTX A3000", True),
            ("NVIDIA RTX 2000 Ada 8GB", "NVIDIA RTX 2000 Ada", True),
            ("Quadro T1000", "NVIDIA Quadro T1000", True),
            ("GTX 960M 4GB GDDR5", "NVIDIA GeForce GTX 960M", True),
            ("Geforce MX150", "NVIDIA GeForce MX150", True),
            ("RX 6600M", "AMD Radeon RX 6600M", True),
            ("Intel Arc A370M", "Intel Arc A370M", True),
            ("Radeon R5 M330", "AMD Radeon R5 M330", True),
            ("UHD 620", "Intel UHD Graphics 620", False),
            ("Intel HD Graphics 620", "Intel HD Graphics 620", False),
            ("Iris Xe", "Intel Iris Xe Graphics", False),
            ("Vega 8", "AMD Radeon Vega 8 Graphics", False),
            ("Radeon 780M", "AMD Radeon 780M", False),
        ],
    )
    def test_names(self, text, expected, dedicated):
        gpu = sn.normalize_gpu(text)
        assert gpu.canonical == expected
        assert gpu.is_dedicated is dedicated

    def test_4k_display_is_not_a_gpu(self):
        assert sn.normalize_gpu("Dell XPS 4K UHD touch").canonical is None

    def test_no_mention_is_unknown(self):
        assert sn.normalize_gpu("Dell Latitude 7490").is_dedicated is None


class TestRamAndStorage:
    @pytest.mark.parametrize(
        ("text", "ram", "storage", "stype"),
        [
            ("16GB RAM 128GB SSD", 16, 128, "SSD"),
            ("8GB RAM 14 inch", 8, None, None),
            ("16GB RAM 15.6 FHD", 16, None, None),
            ("16GB RAM 2 TB SSD", 16, 2048, "SSD"),
            ("32GB 1TB NVMe", 32, 1024, "SSD"),
            ("i5-8265U RAM 8GB SSD 250GB 14 FHD", 8, 250, "SSD"),
            ("i7/16GB/250GB", 16, 250, None),
            ("8GB/256GB", 8, 256, "SSD"),
            ("i5-1135G7; 16/512GB; 14", 16, 512, "SSD"),
            ("R5 40; 16GB/1TB; 15.6", 16, 1024, "SSD"),
            ("i5-11th,8G ddr4,256ssd", 8, 256, "SSD"),
            ("CORE i5 1135 G7 16 256SSD", 16, 256, "SSD"),
            ("RTX 2000 Ada 8GB/32GB/512GB", 32, 512, "SSD"),
            ("i9-12900H; 32GB DDR5; RTX 3080 TI 16GB 4K", 32, None, None),
            ("GTX 1650 4GB 8GB RAM 256GB SSD 1TB HDD", 8, 256, "hybrid"),
            ("8GB 500GB HDD", 8, 500, "HDD"),
            ("4GB RAM 64GB eMMC", 4, 64, "eMMC"),
            ("128GB RAM; 1TB SSD", 128, 1024, "SSD"),
            ("SSD 256GB RAM 8GB", 8, 256, "SSD"),
            ("8GB RAM (do 32GB) 256GB SSD", 8, 256, "SSD"),
            ("Lenovo i5 16 ram 512 ssd", 16, 512, "SSD"),
        ],
    )
    def test_titles(self, text, ram, storage, stype):
        assert sn.normalize_ram(text) == ram
        stor = sn.normalize_storage(text)
        assert stor.capacity_gb == storage
        assert stor.type == stype


class TestCondition:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Laptop kao nov", "used"),
            ("Laptop neoštećen, kao nov", "used"),
            ("Bez oštećenja, polovan", "used"),
            ("Ne fali ništa, polovan", "used"),
            ("Kao nov, ali oštećen ekran", "damaged"),
            ("ostecen ekran", "damaged"),
            ("ne pali se, za dijelove", "damaged"),
            ("ThinkPad X13 13REFURBISHED", "refurbished"),
            ("L14 REFURB", "refurbished"),
            ("Novo, neotpakovano", "new"),
            ("nekorišten", "new"),
            ("korišten", "used"),
            ("HP 840, nova baterija", "unknown"),
            ("Dell, Novi Grad", "unknown"),
        ],
    )
    def test_vocabulary(self, text, expected):
        assert sn.normalize_condition(text)[0] == expected


class TestPostedDate:
    NOW = datetime(2026, 11, 4, 18, 0, tzinfo=timezone.utc)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("2026-11-04T16:30:00+00:00", datetime(2026, 11, 4, 16, 30, tzinfo=timezone.utc)),
            ("Danas u 14:32", datetime(2026, 11, 4, 13, 32, tzinfo=timezone.utc)),
            ("Jučer u 10:00", datetime(2026, 11, 3, 9, 0, tzinfo=timezone.utc)),
            ("Prije 5 minuta", datetime(2026, 11, 4, 17, 55, tzinfo=timezone.utc)),
            ("prije 2 sata", datetime(2026, 11, 4, 16, 0, tzinfo=timezone.utc)),
            ("prije sat vremena", datetime(2026, 11, 4, 17, 0, tzinfo=timezone.utc)),
            ("prije 2 sedmice", datetime(2026, 10, 21, 18, 0, tzinfo=timezone.utc)),
            ("03.11.2026. u 12:00", datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc)),
        ],
    )
    def test_forms(self, text, expected):
        assert sn.parse_posted_datetime(text, now=self.NOW) == expected

    def test_future_dates_are_clamped(self):
        assert sn.parse_posted_datetime("2030-01-01T00:00:00+00:00", now=self.NOW) == self.NOW

    def test_nonsense_is_none(self):
        assert sn.parse_posted_datetime("uskoro", now=self.NOW) is None


class TestMisc:
    def test_price_with_three_digit_thousands(self):
        """'100.000 KM' used to be read as 100 KM."""
        assert sn.normalize_price("100.000 KM").amount_bam is None

    def test_price_on_request(self):
        price = sn.normalize_price("Na upit")
        assert price.amount_bam is None
        assert price.negotiable is True
        assert price.invalid_reason is None

    @pytest.mark.parametrize(
        ("text", "expected"),
        [("Win11", "Windows 11"), ("Windows 10 Pro", "Windows 10"), ("u mint stanju", None),
         ("Linux Mint", "Linux"), ("bez Windowsa", "none"), ("FreeDOS", "DOS")],
    )
    def test_os(self, text, expected):
        assert sn.normalize_os(text) == expected

    def test_battery(self):
        assert sn.normalize_battery("zdravlje baterije 87%") == "87%"
        assert sn.normalize_battery("baterija nova") == "nova"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


@pytest.mark.parametrize(
    ("stated", "dedicated"),
    [("Zasebna", True), ("Integrisana + Zasebna", True), ("Integrisana", False)],
)
def test_graphics_type_stated_in_the_ad_form(stated, dedicated):
    assert sn.normalize_gpu(f"HP ZBook 15 | Vrsta grafičke: {stated}").is_dedicated is dedicated


@pytest.mark.parametrize(
    ("title", "ram"),
    [
        ("Gigabyte A16 Ryzen 7 260 32GB RTX 5060 8GB 1TB", 32),
        ("Asus TUF RTX 3060 16GB 512GB", 16),  # nothing else could be the RAM
        ("Lenovo Legion 512GB RTX 3060 16GB", 16),
    ],
)
def test_graphics_memory_is_not_mistaken_for_ram(title, ram):
    assert sn.normalize_ram(title) == ram
