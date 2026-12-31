"""Edge-case tests for src/services/spec_normalizer.py.

Covers the RAM tail-window regression (drive words must only suppress a
"<N>GB" token when attached directly to the number) plus storage/GPU
false-positive guards called out in the PRD review.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.models.domain import ScreenSpecs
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
            ("Intel Core 5-210H", "Intel Core 5 210H", 2),
            ("Acer TravelMate 16'' FHD, Core5 120 1.4/5.0GHz 16GB", "Intel Core 5 120", 1),
            ("Intel Core Ultra 7 Processor 265U", "Intel Core Ultra 7 265U", 2),
            ("HP laptop 250R G10 15.6\" Core 7 16GB 512GB", "Intel Core 7", None),
            ("ACER TRAVELMATE P2 16 CORE 5 / 16GB DDR5", "Intel Core 5", None),
            ("Notebook HP PB4G1iR 14 5-120U, C8KG1AT", "Intel Core 5 120U", 1),
            ("HP ProBook 4 G1iR 16\" 7-150U 16GB/512GB", "Intel Core 7 150U", 1),
            ("Opremljen je Intel® Core™ 5 120U procesorom", "Intel Core 5 120U", 1),
            ("Intel®Core™i5-1235U", "Intel Core i5-1235U", 12),
            ("Macbook Air M1 8GB", "Apple M1", 1),
            ("MacBook Pro M3 Pro 18GB", "Apple M3 Pro", 3),
            ("Apple MacBook Pro 14 M6 12C-CPU 12C-GPU 16GB 1TB 96W,us", "Apple M6", 6),
            ("Dell Vostro 15 5510 | i5 11. gen", "Intel Core i5 11th Gen", 11),
            ("Thinkbook G2 i5-11th,8G ddr4", "Intel Core i5 11th Gen", 11),
            ("HP Elitebook 840 G7 Core i5 10th gen.", "Intel Core i5 10th Gen", 10),
            ("Lenovo T14 I5 vpro 13-ta generacija 10 cores 24gb ram", "Intel Core i5 13th Gen", 13),
            ("HP Zbook Firefly G8 i7 11ti gen 16gb ram", "Intel Core i7 11th Gen", 11),
            ("MSI Modern 14-A11M i5 8GB", "Intel Core i5", None),  # a model's name, no generation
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

    @pytest.mark.parametrize("text", ["8 core 5 GHz", "16 core 3 GHz turbo", "Ryzen 7 5800H 8 core"])
    def test_core_counts_are_not_core_series_names(self, text):
        assert sn.normalize_cpu(text).canonical in (None, "AMD Ryzen 7 5800H")

    @pytest.mark.parametrize("text", ["HP 15-fd1098nn", "Lenovo 15-120U", "Asus G5-120U", "RAM 5-120"])
    def test_other_dashed_numbers_are_not_core_names(self, text):
        assert sn.normalize_cpu(text).canonical is None

    @pytest.mark.parametrize(
        ("text", "expected", "model"),
        [
            ("Pokreće ga Snapdragon X X1-26-100 procesor", "Qualcomm Snapdragon X X1-26-100", "X1-26-100"),
            ("Snapdragon X Elite (X1E-78-100)", "Qualcomm Snapdragon X Elite X1E-78-100", "X1E-78-100"),
            ("Snapdragon X1P-42-100", "Qualcomm Snapdragon X Plus X1P-42-100", "X1P-42-100"),
            ("Snapdragon X2 Elite X2E-88-100", "Qualcomm Snapdragon X2 Elite X2E-88-100", "X2E-88-100"),
            ("ASUS Vivobook S16 Snapdragon X 16GB", "Qualcomm Snapdragon X", None),
            ("Snapdragon 8cx Gen 3", "Qualcomm Snapdragon", None),
        ],
    )
    def test_snapdragon_keeps_its_series_and_code(self, text, expected, model):
        cpu = sn.normalize_cpu(text)
        assert (cpu.canonical, cpu.model) == (expected, model)

    def test_trademark_signs_do_not_join_words(self):
        assert sn.clean_text("Intel® Core™ 7 / Iris® Xe") == "Intel Core 7 / Iris Xe"

    def test_a_core_i_name_beats_a_core_series_word(self):
        assert sn.normalize_cpu("Intel Core i5 Core 5").canonical == "Intel Core i5"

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

    @pytest.mark.parametrize(
        ("text", "expected", "vram"),
        [
            ("AMD Radeon RX 540X 2 GB GDDR5", "AMD Radeon RX 540X", 2),
            ("HP 850 G5 i7 16GB RAM 512GB NVME AMD RX 540X 2GB", "AMD Radeon RX 540X", 2),
            ("rx 550x", "AMD Radeon RX 550X", None),
            ("Radeon RX 560X 4GB", "AMD Radeon RX 560X", 4),
            ("RX 570X", "AMD Radeon RX 570X", None),
            ("RX580X", "AMD Radeon RX 580X", None),
            ("Radeon RX 540", "AMD Radeon RX 540", None),
            ("Radeon 540X", "AMD Radeon 540X", None),
        ],
    )
    def test_the_x_models_of_the_rx_500s(self, text, expected, vram):
        from src.services.hardware_benchmarks import benchmark_score

        gpu = sn.normalize_gpu(text)
        assert (gpu.canonical, gpu.is_dedicated, gpu.vram_gb) == (expected, True, vram)
        match = benchmark_score("gpu", gpu.canonical)
        assert match is not None and match.tier == "exact", gpu.canonical

    def test_their_memory_is_not_the_ram(self):
        assert sn.normalize_ram("HP 850 G5 i7 16GB RAM 512GB NVME AMD RX 540X 2GB") == 16
        assert sn.normalize_ram("8GB RX 560X 4GB") == 8

    def test_an_rx_model_with_no_x_version_stays_unread(self):
        assert sn.normalize_gpu("RX 6600X").canonical is None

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
            ("MacBook Pro 16 M3 Max 36GB/1TB", 36, 1024, "SSD"),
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


@pytest.mark.parametrize(
    ("cpu", "gpu"),
    [
        ("i5-8250U", "Intel UHD Graphics 620"),
        ("i7-8750H", "Intel UHD Graphics 630"),
        ("i7-4510U", "Intel HD Graphics 4400"),
        ("i5-1035G1", "Intel UHD Graphics G1"),
        ("i7-1065G7", "Intel Iris Plus Graphics"),
        ("i3-1115G4", "Intel UHD Graphics 48EU"),
        ("i5-1135G7", "Intel Iris Xe Graphics"),
        ("i5-11400H", "Intel UHD Graphics 16EU"),
        ("i5-1235U", "Intel Iris Xe Graphics"),
        ("i3-1215U", "Intel UHD Graphics 64EU"),
        ("i5-12500H", "Intel Iris Xe Graphics"),
        ("i7-13620H", "Intel UHD Graphics 64EU"),  # the cut-down H parts
        ("i7-14650HX", "Intel UHD Graphics 16EU"),
        ("Core 7 150U", "Intel Iris Xe Graphics"),
        ("Core Ultra 5 125H", "Intel Arc Graphics"),
        ("Core Ultra 7 155U", "Intel Graphics 4Xe"),
        ("Core Ultra 5 225H", "Intel Arc 130T"),
        ("Core Ultra 7 258V", "Intel Arc 140V"),
        ("Celeron N4020", "Intel UHD Graphics 600"),
        ("Ryzen 5 3500U", "AMD Radeon Vega 8 Graphics"),
        ("Ryzen 5 5500U", "AMD Radeon Vega 7 Graphics"),
        ("Ryzen 7 6800H", "AMD Radeon 680M"),
        ("Ryzen 5 7520U", "AMD Radeon 610M"),
        ("Ryzen 7 7730U", "AMD Radeon Vega 8 Graphics"),
        ("Ryzen 5 7535HS", "AMD Radeon 660M"),
        ("Ryzen 5 7640HS", "AMD Radeon 760M"),
        ("Ryzen 7 8845HS", "AMD Radeon 780M"),
        ("Ryzen 7 250", "AMD Radeon 780M"),
        ("Ryzen AI 9 HX 370", "AMD Radeon 890M"),
        ("Ryzen AI 5 340", "AMD Radeon 840M"),
        ("Ryzen AI 7 445", "AMD Radeon 840M"),
        ("Ryzen AI Max+ 395", "AMD Radeon 8060S"),
        ("Core 3 N355", "Intel UHD Graphics N-series 32EU"),
        ("Celeron N4500", "Intel UHD Graphics N-series"),
        ("Core Ultra 5 325", "Intel Graphics 4Xe3"),  # a Core Ultra 5 322 has half as much
        ("Core Ultra 5 322", "Intel Graphics 2Xe3"),
        ("Snapdragon X X1-26-100", "Qualcomm Adreno X1-45"),
        # Chips whose names say otherwise.
        ("i7-5650U", "Intel HD Graphics 6000"),  # an i7-5500U has HD 5500
        ("i5-5257U", "Intel Iris Graphics 6100"),
        ("i5-4302Y", "Intel HD Graphics 4200"),
        ("i5-11300H", "Intel Iris Xe Graphics"),  # an i5-11400H has UHD
        ("Core 5 220H", "Intel Iris Xe Graphics"),  # a Core 5 210H has UHD
        ("Ryzen 3 7335U", "AMD Radeon 660M"),
        ("Ryzen 9 8940HX", "AMD Radeon 610M"),  # a Ryzen 9 8945HS has a 780M
        ("MacBook Air M2", "Apple M2 GPU"),
        ("M3 Pro", "Apple M3 Pro GPU"),
        ("MacBook Pro 14 M6", "Apple M6 GPU"),
        # The model does not settle it, or there is no built-in graphics.
        ("Core i5 11th gen", None),
        ("Intel Core i7", None),
        ("Ryzen 7 7435HS", None),
        ("Ryzen 5 5600X", None),
        ("i7-8705G", None),
        ("Core 5 205H", None),
    ],
)
def test_integrated_graphics_are_named_by_the_cpu_model(cpu, gpu):
    built_in = sn.integrated_gpu(sn.normalize_cpu(cpu))
    assert (built_in.canonical if built_in else None) == gpu
    if built_in is not None:
        assert built_in.is_dedicated is False


@pytest.mark.parametrize(
    ("text", "kind", "speed"),
    [
        ("16GB DDR4", "DDR4", None),
        ("16GB DDR4-3200", "DDR4", 3200),
        ("RAM 16 GB DDR5 5600MHz", "DDR5", 5600),
        ("LPDDR5X 7500 MT/s 32GB", "LPDDR5X", 7500),
        ("8GB LPDDR4x", "LPDDR4X", None),
        ("3200MHz DDR4 16GB", "DDR4", 3200),
        ("Core i7 13620H 16DDR5 1T", "DDR5", None),
        ("DDR3L 8GB", "DDR3", None),
        ("RTX 4060 8GB GDDR6, 16GB DDR5", "DDR5", None),  # never the card's memory
        ("RTX 4060 8GB GDDR6", None, None),
        ("DDR4 99999", "DDR4", None),  # not a memory speed
        ("i5 8250U 8GB 256 SSD", None, None),
    ],
)
def test_ram_type_and_speed(text, kind, speed):
    assert sn.normalize_ram_type(text) == sn.RamTypeNorm(kind, speed)


@pytest.mark.parametrize(
    ("kind", "gen"), [("DDR4", 4), ("LPDDR5X", 5), ("DDR3", 3), (None, None), ("SDRAM", None)]
)
def test_ram_generation(kind, gen):
    assert sn.ram_generation(kind) == gen


@pytest.mark.parametrize(
    "cpu",
    ["i7-4510U", "i5-6200U", "i5-8250U", "i5-1035G1", "i7-1065G7", "i5-1135G7", "i5-1235U",
     "i7-13620H", "Core 7 150U", "Core Ultra 7 155U", "Core Ultra 5 125H", "Core Ultra 5 225H",
     "Core Ultra 7 258V", "Celeron N4020", "Pentium Silver N5030", "Ryzen 5 3500U",
     "Ryzen 7 4800H", "Ryzen 7 6800H", "Ryzen 5 7520U", "Ryzen 7 8845HS", "Ryzen AI 5 330",
     "Ryzen AI 9 HX 370", "Apple M1", "M4 Max", "Apple M5", "Apple M6"],
)
def test_every_named_integrated_gpu_has_a_benchmark(cpu):
    from src.services.hardware_benchmarks import benchmark_score

    built_in = sn.integrated_gpu(sn.normalize_cpu(cpu))
    match = benchmark_score("gpu", built_in.canonical)
    assert match is not None and match.tier == "exact", built_in.canonical


class TestNewerCpuNames:
    """2025-26 names shops write, and the plain/Ultra Core mix-ups."""

    @pytest.mark.parametrize(
        ("text", "expected", "model"),
        [
            ("AMD Ryzen 5 220U 16GB", "AMD Ryzen 5 220", "220"),
            ("HP ProBook 4 G1a R7 250U 3.3/5.1GHz", "AMD Ryzen 7 250", "250"),
            ("Core Ultra 5 325 16GB", "Intel Core Ultra 5 325", "325"),
            ("Core Ultra X7 358H", "Intel Core Ultra X7 358H", "358H"),
            ("ASUS X1504MA-BQ058 C5-320U 16GB/512GB", "Intel Core 5 320U", "320U"),
            ("Ultra 5 320 16GB", "Intel Core 5 320", "320"),
            ("Ultra 5 120U", "Intel Core 5 120U", "120U"),
            ("HP ProBook 4 G1iR 14 U5-120U", "Intel Core 5 120U", "120U"),
            ("Core 5 225U 16GB", "Intel Core Ultra 5 225U", "225U"),
            ("Core 3 304", "Intel Core 3 304", "304"),
            ("APPLE MacBook Neo 13\" A18 Pro 6C CPU", "Apple A18 Pro", "A18 Pro"),
            ("Apple MacBook Neo A18 256GB", "Apple A18 Pro", "A18 Pro"),
        ],
    )
    def test_names(self, text, expected, model):
        cpu = sn.normalize_cpu(text)
        assert (cpu.canonical, cpu.model) == (expected, model)

    @pytest.mark.parametrize("text", ["Samsung Galaxy A18 telefon", "Radeon R7 250 2GB", "Ultra 5 300 nits"])
    def test_not_these(self, text):
        assert sn.normalize_cpu(text).model is None

    def test_a18_pro_brings_its_graphics(self):
        assert sn.integrated_gpu(sn.normalize_cpu("A18 Pro")).canonical == "Apple A18 Pro GPU"


class TestNamesReadAsAnotherCpu:
    """Names in December 2026 ads that were read as a different processor, or
    as a family only although the ad gives the number."""

    @pytest.mark.parametrize(
        ("text", "expected", "model"),
        [
            # the plain Core 5 205H, whose number does not end in 0
            ("Lenovo LOQ 15IRH11E Core 5 205H/16GB", "Intel Core 5 205H", "205H"),
            ("Model procesora: Intel Core 5-205H", "Intel Core 5 205H", "205H"),
            # a shop's code (i5, 12 GB, 256 GB) behind the ASUS model number
            ("Laptop ASUS VivoBook 14 X1404VA-I512256", "Intel Core i5 13th Gen", None),
            ("ASUS VivoBook 15 X1504ZA-I38128", "Intel Core i3 12th Gen", None),
            ("ASUS VivoBook 14 X1404VA-I38128 i3-1315U 8GB 128GB Win11", "Intel Core i3-1315U", "1315U"),
            ("ASUS VivoBook X1404VA-I38128 14\" 1920x1080 , Core i3-1315U 8GB", "Intel Core i3-1315U", "1315U"),
            # Intel's Core m, not Apple's M5
            ("HP X2 1012-G1 Core m5-6y54, bolji od Apple tableta", "Intel Core m5-6Y54", "6Y54"),
            ("MacBook 12 Core m3-7Y32 8GB", "Intel Core m3-7Y32", "7Y32"),
            ("Apple MacBook 12\" Core m3 8GB", "Intel Core m3", None),
            ("Apple MacBook Air 8-core M3 16GB", "Apple M3", "M3"),
            ("Apple MacBook Air 10 core M5 16GB", "Apple M5", "M5"),
            # the number of the graphics card
            ("Laptop ASUS TUF Gaming A17 Ryzen 7 4060", "AMD Ryzen 7", None),
            ("ASUS TUF Ryzen 7 4060 AMD Ryzen 7 7735HS", "AMD Ryzen 7 7735HS", "7735HS"),
            # names without a letter, or with the words swapped or left out
            ("HP OmniBook 3 16 AMD Ryzen 3 30 2.4 GHz 8GB", "AMD Ryzen 3 30", "30"),
            ("Lenovo IdeaPad Slim 3 15.6\" Ryzen 5 40 82XQ01RFHV", "AMD Ryzen 5 40", "40"),
            ("ASUS Vivobook S14 M3407KA R5 AI 330 4C/8T 16GB", "AMD Ryzen AI 5 330", "330"),
            ("Laptop Asus Vivobook S14 14 OLED R5 330 16GB 1TB", "AMD Ryzen AI 5 330", "330"),
            ("ASUS VivoBook S M3407KA 14\"/AI 7 350/16GB/1TB", "AMD Ryzen AI 7 350", "350"),
            ("HP ProBook Ryzen 5 AI 340 16GB", "AMD Ryzen AI 5 340", "340"),
            ("Ryzen AI 9 370 32GB", "AMD Ryzen AI 9 HX 370", "HX 370"),
            ("Acer Nitro V16 AI R9-365 2.0/5.0GHz 16GB", "AMD Ryzen AI 9 365", "365"),
            ("HP EliteBook 6G1ah16 R5-220, C17VETC#BED", "AMD Ryzen 5 220", "220"),
            ("HP 200 G2a 16GB512GB Ryzen 5 220,16GB RAM", "AMD Ryzen 5 220", "220"),
            ("HP OmniBook 5 16\", AMD Ryzen AI 7 16GB DDR5", "AMD Ryzen AI 7", None),
            ("ASUS Vivobook 15 15 6 FHD 60Hz IC5 320 6C 6T 8GB", "Intel Core 5 320", "320"),
            ("NOT HP PB4G1iR 16 7 150U C87TFET", "Intel Core 7 150U", "150U"),
            ("Microsoft Surface 7 Snapdragon Elite", "Qualcomm Snapdragon X Elite", None),
            ("HP OmniBook 3 16-ct0225ngx Snapdragon C1 8GB", "Qualcomm Snapdragon C1", None),
        ],
    )
    def test_names(self, text, expected, model):
        cpu = sn.normalize_cpu(text)
        assert (cpu.canonical, cpu.model) == (expected, model)

    @pytest.mark.parametrize(
        ("text", "family"),
        [
            ("Dell Latitude i5 R5 330 2GB", "Intel Core i5"),  # a Radeon R5 beside an Intel
            ("Dell Latitude E5570, i5 6300u, amd r7 360 2gb", "Intel Core i5"),
            ("AMD Radeon R7 350 2GB", None),
            ("Ryzen 5 40 W punjač", "AMD Ryzen 5"),
        ],
    )
    def test_radeon_cards_are_not_processors(self, text, family):
        assert sn.normalize_cpu(text).family == family


class TestGamingCards:
    """The card of a gaming laptop whose ad does not write "RTX"."""

    @pytest.mark.parametrize(
        ("text", "expected", "vram"),
        [
            ("Core 5 205H/16GB 512 GB SSD Nvidia GF. 3050-4GB Purple", "NVIDIA GeForce RTX 3050 Laptop", 4),
            ("Alienware gaming laptop, GFX 3070, 15.6\"", "NVIDIA GeForce RTX 3070 Laptop", None),
            ("i7 10850H / 32GB RAM / NVIDIA 1050/15.6\" FHD", "NVIDIA GeForce GTX 1050 Laptop", None),
            ("Gigabyte NB Gaming A16 Ryzen 7 260, 5050 8GB, 165Hz", "NVIDIA GeForce RTX 5050 Laptop", 8),
            ("32GB DDR5, 512GB,3050 4GB", "NVIDIA GeForce RTX 3050 Laptop", 4),
        ],
    )
    def test_named_by_number(self, text, expected, vram):
        gpu = sn.normalize_gpu(text)
        assert (gpu.canonical, gpu.is_dedicated, gpu.vram_gb) == (expected, True, vram)

    @pytest.mark.parametrize("text", ["HP Victus 15-fa2050nw 16GB", "Lenovo i5-4050 8GB", "ekran 1920 x 1080", "cijena 3,050 8GB"])
    def test_other_numbers_are_no_card(self, text):
        assert sn.normalize_gpu(text).canonical is None
        assert sn.card_by_number(text) is None

    @pytest.mark.parametrize(
        ("title", "card"),
        [
            # the lists ASUS published for its 2022, 2023 and 2024 models
            ("ASUS TUF FX507ZC4-HN081", "RTX 3050"), ("ASUS ROG G513RM", "RTX 3060"),
            ("ASUS ROG GU603ZX", "RTX 3080 Ti"), ("ASUS TUF FX607VU-RL048", "RTX 4050"),
            ("ASUS ROG G614JVR", "RTX 4060"), ("ASUS ROG G713PI", "RTX 4070"),
            ("ASUS ROG G634JZR", "RTX 4080"), ("ASUS TUF FA506NF", "RTX 2050"),
            ("ASUS TUF FX507ZV4", "RTX 4060"),
            # 2021 and 2025, where the same letter is another card
            ("ASUS ROG G513QM", "RTX 3060"), ("ASUS ROG G614PM-RV248W", "RTX 5060"),
            ("ASUS ROG Strix G614PR-RV036", "RTX 5070 Ti"), ("ASUS ROG G815LW", "RTX 5080"),
            ("ASUS TUF FA608UHI-LT293", "RTX 5050"),
            ("MSI Thin B13UC", "RTX 3050"), ("MSI Cyborg 15 A13VEK-2005", "RTX 4050"),
            ("MSI Crosshair 18 HX AI A2XWGXKG-083", "RTX 5070"),
        ],
    )
    def test_told_by_the_model_code(self, title, card):
        gpu, code = sn.card_by_model_code(title)
        assert gpu.canonical == f"NVIDIA GeForce {card} Laptop" and gpu.is_dedicated
        assert code in title

    @pytest.mark.parametrize(
        "title",
        [
            "ASUS TUF FX517ZR",  # a 3070 Ti here, a 3070 in the FX507ZR
            "ASUS ROG G750JZ", "ASUS ROG G512LW", "ASUS ROG GA402RJ", "ASUS TUF FA617NS",  # other years, or Radeon
            "ASUS ROG GZ302EA",  # no card at all
            "MSI Raider B2WH-232", "HP G614PR", "Lenovo B13VE",
        ],
    )
    def test_codes_that_settle_nothing(self, title):
        assert sn.card_by_model_code(title) is None

    @pytest.mark.parametrize(
        ("title", "gaming"),
        [
            ("LENOVO LOQ 15IRX10 83JE01JRHV", True), ("Laptop HP Victus 15", True), ("Lenovo Legion 5 Pro", True),
            ("MSI Cyborg 15", True), ("Gigabyte NB Gaming A16", True), ("Lenovo IdeaPad Gaming 3", True),
            ("Lenovo Legion Go S", False), ("ASUS ROG Ally X", False), ("ASUS ROG Flow Z13", False),
            ("MSI Modern 15", False), ("Lenovo IdeaPad Slim 3", False), ("HP laptop za gaming", False),
        ],
    )
    def test_lines_only_sold_with_a_card(self, title, gaming):
        assert sn.is_gaming_line(title) is gaming


class TestSizesThatAreSomethingElse:
    """Figures that December 2026 ads had read as memory or storage."""

    @pytest.mark.parametrize(
        ("text", "ram", "storage"),
        [
            # the "G" of a model's generation is no gigabyte
            ("Poslovni laptop HP EliteBook 8 G1i 14", None, None),
            ("LENOVO ThinkBook 16 G9 IRL", None, None),
            ("Laptop HP 250 G10 AK9Q2ATW/32GB", 32, None),
            ("HP 250 G8 16g 512g", 16, 512),
            # the graphics card's memory
            ("HP 470 G7 i5-10210U/16/256/1tb/grafička 2gb", 16, 1024),
            ("ACER V3 i7-4702MQ / 16GB / SSD/ NVIDIA 750M 4GB", 16, None),
            ("i7 6700HQ; NVIDIA 4GB; 20GB", 20, None),
            ("HP ZBook 15 Fury/T1200 4GB DDR6", None, None),
            ("Intel Core 5 210H, 3050 6GB, 8GB, 512GB", 8, 512),
            # a figure run together with the clock speed, a drive in "TB"
            ("Ryzen 3 30, 4.1GHz8GB DDR4", 8, None),
            ("Asus Ryzen 5 40 2.8 GHz 8GB SSD 512 TB", 8, 512),
            ("ThinkPad i7 16GB SSD GTX950m", 16, None),
            ("Lenovo ThinkPad E14 i5-1135G7/32GB/256 M2", 32, 256),
            # titles cut short or run together
            ('HP EliteBook 640 G11 U7/16/51214" FHD', 16, 512),
            ("HP PB4G1iR16 5-120U 16 16GB/5116'' FHD", 16, 512),
            ('HP EliteBook 8 16 G2i U7/16/51 16" FHD', 16, 512),
            ('HP EliteBook 6 G1i 14 U5/16/2514" FHD', 16, 256),
            ("ASUS VivoBook E1504FA, Ryzen 3 308GB DDR5, 256GB", 8, 256),
        ],
    )
    def test_sizes(self, text, ram, storage):
        assert (sn.normalize_ram(text), sn.normalize_storage(text).capacity_gb) == (ram, storage)

    @pytest.mark.parametrize("text, ram, storage", [
        ("U5 225U/16/512/Touch/W11P", 16, 512), ("i5/8/500/30cycle", 8, 500), ("Intel N100/8/128/UHD", 8, 128),
        ("R7/16/512/15,6\"", 16, 512), ("A18 Pro 256/8GB", 8, 256), ("i5 120U; 512/16GB; 15,6''", 16, 512),
        # The number before the memory is the CPU's.
        ("Ultra 5 322/16GB/512GB/15.3\"", 16, 512), ("AI 7 350/16GB/1TB/Win11", 16, 1024),
        ("A6 6310/4GB/120SSD", 4, 120), ("Core 5 320/16GB", 16, None),
    ])
    def test_sizes_between_slashes(self, text, ram, storage):
        assert (sn.normalize_ram(text), sn.normalize_storage(text).capacity_gb) == (ram, storage)

    @pytest.mark.parametrize("text, inches", [
        ("gtx 980m 8gb,17.3\"", 17.3), ("AMD Ryzen 5 7520U,15.6\" FHD", 15.6), ("3,15.6\"", None),
    ])
    def test_a_screen_right_after_a_comma(self, text, inches):
        assert sn.normalize_screen_inches(text) == inches

    @pytest.mark.parametrize("text, cpu", [
        ("HP 8540p i7-M620/8/300", "Intel Core i7-620M"), ("Core(TM) i5 CPU M 520 @ 2.4GHz", "Intel Core i5-520M"),
        ("Alienware i7 q820, 8GB", "Intel Core i7-820QM"), ("Chromebook MediaTek Kompanio 540", "MediaTek Kompanio 540"),
        ("i5 M.2 512GB", "Intel Core i5"), ("i5 M500GB", "Intel Core i5"),
    ])
    def test_the_first_core_i_chips_as_windows_shows_them(self, text, cpu):
        assert sn.normalize_cpu(text).canonical == cpu

    @pytest.mark.parametrize("text, gpu", [
        ("Nvidia  NVS 5100 1 GB", "NVIDIA NVS 5100M"), ("ATI Fire Pro M5950", "AMD FirePro M5950"),
        ("FirePro W5170M", "AMD FirePro W5170M"), ("Radeon Pro 560X", "AMD Radeon Pro 560X"),
        ("RTX 2000", "NVIDIA RTX 2000 Ada"), ("RTX 3000", "NVIDIA Quadro RTX 3000"),
        ("GTX 880 4GB", "NVIDIA GeForce GTX 880M"), ("GTX 980", "NVIDIA GeForce GTX 980 Laptop"),
    ])
    def test_cards_of_business_and_older_laptops(self, text, gpu):
        assert sn.normalize_gpu(text).canonical == gpu

    def test_an_880m_next_to_an_intel_chip_is_a_geforce(self):
        assert sn.normalize_gpu("i7 4 Gen Intel GTC 880M 8 giga").canonical == "NVIDIA GeForce GTX 880M"
        assert sn.normalize_gpu("Ryzen AI 9 365, 880M grafika").canonical == "AMD Radeon 880M"

    def test_drives_laptops_come_with(self):
        assert all(sn.drive_sold(gb) for gb in (120, 222, 238, 477, 500, 1000, 1500, 2000))
        assert not any(sn.drive_sold(gb) for gb in (100, 2470, 5116))
        assert sn.same_drive(1000, 1024) and sn.same_drive(477, 512) and not sn.same_drive(240, 256)


class TestShorthandAndNSeries:
    """Names in December 2026 ads that were read as no CPU, or a family only:
    Intel's N-series without "Intel", and Core numbers after "IC5", "C5", "i5"
    or "Intel 7". Each is a chip the benchmark list scores."""

    @pytest.mark.parametrize(
        ("text", "expected", "model"),
        [
            ("HP Laptop 15-fd0519ng N150 4GB 128GBUFS", "Intel N150", "N150"),
            ("HP Laptop 15.6\" Processor N100 4GB 128GB", "Intel N100", "N100"),
            ("HP Laptop 17.3\" N4500 8GB 512GB", "Intel Celeron N4500", "N4500"),
            ("BLACKVIEW AceBook 5 15.6\" N6000 8GB/256GB SSD", "Intel Pentium Silver N6000", "N6000"),
            ("Acer Swift SF113-31 pentium Quadro N4200/4/180", "Intel Pentium N4200", "N4200"),
            ("Dell Latitude 3120 Celeron N4020 4GB", "Intel Celeron N4020", "N4020"),
            ("Model procesora: Intel N355", "Intel Core 3 N355", "N355"),
            ("Laptop HP 200 G2i 16 Intel Core 3 N355 D89R9ET", "Intel Core 3 N355", "N355"),
            ("HP 200G2i16 3N355 16 8GB/51216 FHD", "Intel Core 3 N355", "N355"),
            ("ACER Aspire Lite AL15-36P i3 N350 8GB 512GB SSD", "Intel Core 3 N350", "N350"),
            ("Acer Extensa EX215-33-30RD 15,6\"/i3-N305/8GB/512SSD", "Intel Core i3-N305", "N305"),
            ("ASUS Vivobook 15 15 6 FHD 60Hz IC3 100U 6C 8T 8GB DDR5", "Intel Core 3 100U", "100U"),
            ("ASUS TUF Gaming F16 16 FHD 144Hz IC5 205H 8C 12T 16GB DDR5", "Intel Core 5 205H", "205H"),
            ("ASUS Vivobook 16 FHD OLED 60Hz IC9 270H 14C 20T 24GB", "Intel Core 9 270H", "270H"),
            ("Dell Pro 16|C5 120U|16GB", "Intel Core 5 120U", "120U"),
            ("ASUS TUF Gaming F16 FX607VJR-TU307 Intel 7 230H 16GB", "Intel Core 7 230H", "230H"),
            ("Laptop DELL Inspiron 14 i5 120U 24GB DDR5 TOUCHSCREEN", "Intel Core 5 120U", "120U"),
            ("ALIENWARE 16 AURORA GAMING, i7 240H, RTX5060", "Intel Core 7 240H", "240H"),
            ("Lenovo i7-155H 32GB", "Intel Core Ultra 7 155H", "155H"),
            ("ASUS ZenBook 14 OLED 3K Intel Ultra 225H 16GB s512GB", "Intel Core Ultra 5 225H", "225H"),
        ],
    )
    def test_names(self, text, expected, model):
        from src.services.hardware_benchmarks import benchmark_score

        cpu = sn.normalize_cpu(text)
        assert (cpu.canonical, cpu.model) == (expected, model)
        match = benchmark_score("cpu", cpu.canonical)
        assert match is not None and match.tier == "exact", cpu.canonical

    @pytest.mark.parametrize(
        "text",
        [
            "Dell Inspiron N5030 Core 2 Duo",  # Dell's laptop, not the Pentium Silver N5030
            "Dell Inspiron N4020 4GB 320GB",
            "Samsung N150 netbook",
            "Lenovo N22 Chromebook",
            "Asus N550JV i7",
            "HP OMEN 16-N0023 AMD Ryzen 7",
            "Fujitsu Lifebook N532 Core i5 3rd gen",
            "USB-C3 120Hz",
            "Laptop i5 8GB 256 SSD",
        ],
    )
    def test_not_these(self, text):
        assert sn.normalize_cpu(text).model is None


class TestSlipsAndLoneNumbers:
    """CPUs and cards of December 2026 ads that were read as none, in part or
    as another one: misspelled, or with the number apart from the name."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("HP Elitebook 8 G1a 16'' Ryzen AL5 340W 16GB 500GB NVME", "AMD Ryzen AI 5 340"),
            ("HP EliteBook 8 G1A 16'' Ryzen AL 5 340 16GB 500GB SSD", "AMD Ryzen AI 5 340"),
            ("ASUS Zenbook 14 UX3480KA-U1380 14\"FHD+ OLED RAI5-330 4C/8T", "AMD Ryzen AI 5 330"),
            ("ASUS ProArt P16 H7606WM-SR145 16\"3K OLED TOUCH RAI9-HX 370", "AMD Ryzen AI 9 HX 370"),
            ("Hp 855 G8/Rayzen 3pro/8gb ram/512gb ssd", "AMD Ryzen 3"),
            ("Laptop HP ProBook 4 Ryzen 5 5 220/16GB DDR5/512 GB", "AMD Ryzen 5 220"),
            ("ASUS Vivobook 15 15.6\" Ryzen 5 125 8GB/512GB", "AMD Ryzen 5 125"),
            ("Lenovo IdeaPad Slim 3 15.3\" Ryzen 7 155 8GB/512GB", "AMD Ryzen 7 155"),
            ("Intel(R) Core(TM) 13-5005U CPU @ 2.00GHz", "Intel Core i3-5005U"),
            ("Acer i5 core TM 10210U 14\" 8/256 GB", "Intel Core i5-10210U"),
            ("INTEL CORE I5 VPRO 8350", "Intel Core i5-8350"),
            ("HP PB4G1iR16 16'' FHD, i5-120 16GB DDR5, 512GB SSD", "Intel Core 5 120"),
            ("Laptop HP 15-fd0124nm i316GB512GBDOS", "Intel Core i3"),
            ("ASUS ROG Strix G16 16\" 2.5K Core Ultra 9 290HX 32GB RAM", "Intel Core Ultra 9 290HX"),
            ("Acer E5-522G A8-7410APU/8/128", "AMD A8-7410"),
            ("Hp A6 6310/4GB/120SSD/17.3/4H", "AMD A6-6310"),
            ("Acer Aspire ES1 523 AMD Quad Core A8 8GB RAM 256SSD", "AMD A8"),
            ("AMD PRO A10 8730B", "AMD A10-8730B"),
            ("ASUS Zenbook A14 Snapdragon X1-100", "Qualcomm Snapdragon X"),
            ("Snapdragon X Elite X1 26 100", "Qualcomm Snapdragon X X1-26-100"),  # the code is no Elite's
            ("Snapdragon X Elite - X1E78100", "Qualcomm Snapdragon X Elite X1E-78-100"),
            ("IdeaPad Slim 3 Snapdragon X/16GB | PROCESOR - Snapdragon X X1-26-100", "Qualcomm Snapdragon X X1-26-100"),
        ],
    )
    def test_cpu(self, text, expected):
        assert sn.normalize_cpu(text).canonical == expected

    @pytest.mark.parametrize("text", ["i5-120 GB", "i5-240 SSD", "Samsung A8 2018", "A6 2000 stranica", "Ryzen 5 250 SSD"])
    def test_no_cpu_model(self, text):
        assert sn.normalize_cpu(text).model is None

    @pytest.mark.parametrize(
        ("text", "named", "expected"),
        [
            ("GEEKOM GeekBook 125U 16GB/500GB Win11 Pro X16-125U", None, "Intel Core Ultra 5 125U"),
            ("ASUS ROG Strix G16 17-13650HX RTX 4060 16GB", None, "Intel Core i7-13650HX"),
            ("INTEL I5 12th 1235U 16GB SSD", "Intel Core i5 12th Gen", "Intel Core i5-1235U"),
            ("Procesor dodatno: 8940HX", "AMD Ryzen 9", "AMD Ryzen 9 8940HX"),
            ("Procesor dodatno Processor 120U", "Intel Core 5", "Intel Core 5 120U"),
            ("ZenBook S 14 procesora : 258V", "Intel Core i7", "Intel Core Ultra 7 258V"),
            ("Core Ultra 7 Series 2 255H", "Intel Core Ultra 7", "Intel Core Ultra 7 255H"),
            ("Laptop Asus 17.3 Inc/ N3540/4gb/IntelHD", None, "Intel Pentium N3540"),
            ("Lenovo 5500U 16GB", "AMD Ryzen 5", "AMD Ryzen 5 5500U"),
            ("Lenovo 5500U 16GB", None, None),  # an i7 or a Ryzen 5
            ("Laptopi: 1235U, 1335U", "Intel Core i5", None),  # two laptops
            ("Model procesora: 9980HK", "Intel Core i7", None),  # an i9's number
            ("i5 8th 1235U", "Intel Core i5 8th Gen", None),
            ("HP ELITEBOOK X360 1030G7 256GB", None, None),  # the laptop's name
            ("Dell Inspiron N3010", None, None),
            ("GT 540M, ekran 1080p, 220V", None, None),
        ],
    )
    def test_cpu_by_number(self, text, named, expected):
        cpu = sn.cpu_by_number(text, sn.normalize_cpu(named) if named else None)
        assert (cpu.canonical if cpu else None) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Laptop Lenovo GForce 920m 4GB i5-5200U Ram 8GB", "NVIDIA GeForce 920M"),
            ("Dell Precision 3480 i7 - RTX.A500- 32GB DDR5", "NVIDIA RTX A500"),
            ("Lenovo ThinkPad P14s G5 Ultra 7 155H/32GB/1TB/ RTX 500", "NVIDIA RTX 500 Ada"),
            ("Lenovo ThinkPad P53s i7-8565-16GB-512GB Nvidia P520 2GB", "NVIDIA Quadro P520"),
            ("Lenovo P70 Intel i7 6820hq 17.3\" 4k 4gb ddr5 m3000m", "NVIDIA Quadro M3000M"),
            ("LAPTOP THINKPAD P52 INTEL I7 8850H 16GB P1000 4GB GRAFIKA", "NVIDIA Quadro P1000"),
            ("Dell precision m4800 Zasebna nvidia k2100", "NVIDIA Quadro K2100M"),
            ("HP G4 470 / 17,3 / i5 7200u / 16gb / MX 930", "NVIDIA GeForce 930MX"),
            ("MSI i7-2670QM / 2 graf GT 635 od 2gb", "NVIDIA GeForce 635M"),
        ],
    )
    def test_card(self, text, expected):
        from src.services.hardware_benchmarks import benchmark_score

        gpu = sn.normalize_gpu(text)
        assert (gpu.canonical, gpu.is_dedicated) == (expected, True)
        assert benchmark_score("gpu", gpu.canonical).tier == "exact"

    @pytest.mark.parametrize("text", ["Lenovo P500 8GB", "Lenovo P500 4GB RAM", "MX 500 SSD", "RTX 500GB", "Dell Precision M4800"])
    def test_no_card(self, text):
        assert sn.normalize_gpu(text).canonical is None


class TestScreenAndBattery:
    """The screen's quality and the battery's capacity, from the makers'
    catalogs (Icecat, HP's parts list, Apple) and from ads."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ('39.6 cm (15.6") 1920 x 1080 pixels IPS-Level 250 cd/m² 45% 60 Hz',
             dict(width_px=1920, height_px=1080, panel="IPS", refresh_hz=60, nits=250, gamut_p3_pct=45)),
            ('39.6 cm (15.6") 1920 x 1080 pixels TN 300 cd/m² 45%',
             dict(width_px=1920, height_px=1080, panel="TN", nits=300, gamut_p3_pct=45)),
            ("RAW PANEL 15.6 FHD UWVA 300n144Hz",
             dict(width_px=1920, height_px=1080, panel="IPS", refresh_hz=144, nits=300)),
            ("RAW PANEL 17.3 FHD 300 UWVA W/CBL", dict(width_px=1920, height_px=1080, panel="IPS", nits=300)),
            ("RAW PANEL 14 HD SVA 220", dict(width_px=1366, height_px=768, panel="TN", nits=220)),
            ("16.2-inch Liquid Retina XDR, 3456 × 2234, 500 nits, 120 Hz ProMotion",
             dict(width_px=3456, height_px=2234, panel="mini-LED", refresh_hz=120, nits=500, gamut_p3_pct=100)),
            ("ASUS Zenbook 14 OLED 2.8K 120Hz 16GB",
             dict(width_px=2880, height_px=1800, panel="OLED", refresh_hz=120)),
            ('Lenovo LOQ 15.6" FHD IPS 144Hz RTX 4050',
             dict(width_px=1920, height_px=1080, panel="IPS", refresh_hz=144)),
            ("Ekran 15.6 WUXGA IPS 300 nits 100% sRGB",
             dict(width_px=1920, height_px=1200, panel="IPS", nits=300, gamut_p3_pct=74)),
            ("Lenovo IdeaPad 3 15 FHD TN", dict(width_px=1920, height_px=1080, panel="TN")),
            ("HDMI 4K izlaz, ekran FHD", dict(width_px=1920, height_px=1080)),
            ("Rezolucija: 1920 x 1080", dict(width_px=1920, height_px=1080)),
            # Exact pixels right after a name win; a name well before them stays.
            ("Dell Pro 14 PC14250 14 FHD 1920x1200 Intel Core 5", dict(width_px=1920, height_px=1200)),
            ("ASUS Zenbook 2.8K OLED | Rezolucija: 1920 x 1080", dict(width_px=2880, height_px=1800, panel="OLED")),
        ],
    )
    def test_screen(self, text, expected):
        assert sn.normalize_screen(text) == ScreenSpecs(**expected)

    @pytest.mark.parametrize(
        "text",
        ["Laptop Dell Latitude 7410 x360 i5", "HP 250 G9 FHD kamera Intel UHD Graphics", "Laptop 2k KM hitno",
         "Intel HD Graphics 620", "HDMI 4K izlaz", "GRAFIKA: INTEL UHD\nEKRAN: 17\"",
         "HP Probook 650 G4 i5-8250U/16/256/ UHD", None],
    )
    def test_not_a_screen(self, text):
        assert sn.normalize_screen(text) is None

    @pytest.mark.parametrize(
        ("text", "wh"), [("baterija 56Wh", 56.0), ("Battery 52,6 Wh", 52.6), ("punjač 65W", None), ("200 kWh", None)]
    )
    def test_battery_capacity(self, text, wh):
        assert sn.normalize_battery_wh(text) == wh
