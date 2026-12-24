"""Hardware an ad leaves out, taken from other ads for the same laptop."""

from __future__ import annotations

from src.models.domain import CatalogCheck, Listing
from src.services.listing_parser import parse_specs, spec_confidence
from src.services.model_inference import LINE_CONFIDENCE_COST, ModelEvidence, borrow_hardware


def ad(title: str, listing_id: str = "x", *, description: str = "", price: float = 1000.0, **kw) -> Listing:
    specs = parse_specs(title, description, {})
    return Listing(
        listing_id=listing_id, title=title, description=description, price=price, currency="BAM",
        parsed_specs=specs, confidence=spec_confidence(specs, price), **kw,
    )


def borrow(target: Listing, *others: Listing) -> Listing:
    return borrow_hardware(target, ModelEvidence.gather([target, *others]))


class TestExactCodes:
    def test_the_cpu_of_another_ad_for_the_same_code(self):
        target = ad("HP ProBook 4 G1i 14 B9YX6ET 16GB 512GB")
        got = borrow(target, ad("HP ProBook 4 G1i 14 B9YX6ET Core Ultra 5 225U 8GB", "a"))
        cpu, gpu = got.parsed_specs.cpu, got.parsed_specs.gpu
        assert (cpu.normalized_name, cpu.brand, cpu.model) == ("Intel Core Ultra 5 225U", "Intel", "225U")
        assert (cpu.inferred_from, cpu.inferred_exact) == ("another ad for the HP B9YX6ET", True)
        assert (gpu.normalized_name, gpu.from_cpu, gpu.inferred_from) == ("Intel Graphics 4Xe", True, None)
        # As good as the ad naming it: no cost.
        assert got.confidence == round(target.confidence + spec_confidence(got.parsed_specs, 1000.0)
                                       - spec_confidence(target.parsed_specs, 1000.0), 2)
        assert got.confidence > target.confidence

    def test_the_cpu_brings_its_own_graphics(self):
        # What the ad calls them does not matter: the code tells the CPU for sure.
        got = borrow(ad("HP ProBook 4 G1i 14 B9YX6ET 16GB Intel Arc"),
                     ad("HP ProBook 4 G1i 14 B9YX6ET Core Ultra 5 225U", "a")).parsed_specs.gpu
        assert (got.normalized_name, got.raw, got.from_cpu) == ("Intel Graphics 4Xe", "Intel Arc Graphics", True)

    def test_a_part_the_makers_specs_speak_to_is_not_taken_from_other_ads(self):
        target = ad("HP ProBook 4 G1i 14 B9YX6ET 16GB 512GB")
        evidence = ModelEvidence.gather([target, ad("HP ProBook 4 G1i 14 B9YX6ET Core Ultra 5 225U RTX 4050", "a")])
        checked = target.model_copy(update={"parsed_specs": target.parsed_specs.model_copy(update={
            "catalog": CatalogCheck(source="HP's parts list for the HP B9YX6ET", checked=["cpu", "gpu"]),
        })})
        assert borrow_hardware(checked, evidence) is checked
        # The CPU still comes from other ads when the specs say only the graphics.
        gpu_only = checked.model_copy(update={"parsed_specs": checked.parsed_specs.model_copy(update={
            "catalog": CatalogCheck(source="HP's parts list for the HP B9YX6ET", checked=["gpu"]),
        })})
        got = borrow_hardware(gpu_only, evidence).parsed_specs
        assert got.cpu.normalized_name == "Intel Core Ultra 5 225U"
        assert (got.gpu.normalized_name, got.gpu.is_dedicated) == ("Intel Graphics 4Xe", False)

    def test_a_part_the_makers_specs_contradict_is_no_evidence(self):
        said = ad("HP ProBook 4 G1i 14 B9YX6ET Core Ultra 5 225U", "a")
        contradicted = said.model_copy(update={"parsed_specs": said.parsed_specs.model_copy(update={
            "catalog": CatalogCheck(source="HP's parts list for the HP B9YX6ET", checked=["cpu"],
                                    disagreed={"cpu": ("Intel Core Ultra 5 225U", "Intel Core Ultra 7 255U")}),
        })})
        assert ModelEvidence.gather([contradicted]).cpus == {}

    def test_ads_for_one_code_that_disagree_give_nothing(self):
        target = ad("HP 250 G10 B9YN9ET 16GB")
        got = borrow(target, ad("HP 250 G10 B9YN9ET i5-1334U", "a"), ad("HP 250 G10 B9YN9ET i3-1315U", "b"))
        assert got is target

    def test_a_dedicated_gpu_from_the_same_code(self):
        target = ad("HP Victus 15-fa2082wm 16GB 512GB")
        got = borrow(target, ad("HP Victus 15-fa2082wm i5-13420H RTX 4050 16GB", "a"))
        cpu, gpu = got.parsed_specs.cpu, got.parsed_specs.gpu
        assert cpu.normalized_name == "Intel Core i5-13420H"
        assert (gpu.normalized_name, gpu.is_dedicated, gpu.gpu_type) == (
            "NVIDIA GeForce RTX 4050 Laptop", True, "dedicated")
        assert gpu.inferred_from == "another ad for the HP 15-fa2082wm"

    def test_a_card_only_the_model_code_tells_is_taken_from_an_ad_that_names_it(self):
        target = ad("ASUS ROG Strix G614PR-RV036 32GB")
        assert target.parsed_specs.gpu.inferred_from == "its model code G614PR"
        named = ad("ASUS ROG Strix G614PR-RV036 R9 8940HX RTX 5070 Ti", "a")
        assert borrow(target, named).parsed_specs.gpu.inferred_from == "another ad for the ASUS G614PR-RV036"
        # A card read from the code is no evidence for other ads.
        assert ModelEvidence.gather([target]).gpus == {}

    def test_a_gaming_laptop_keeps_its_unknown_card_with_a_borrowed_cpu(self):
        target = ad("Lenovo LOQ 15IRX10 83JE01JRHV 16GB")
        got = borrow(target, ad("Lenovo LOQ 15IRX10 83JE01JRHV i7-13650HX", "a")).parsed_specs
        assert got.cpu.normalized_name == "Intel Core i7-13650HX"
        assert (got.gpu.normalized_name, got.gpu.is_dedicated) == (None, True)

    def test_an_ad_that_names_no_dedicated_gpu_does_not_lend_one(self):
        target = ad("HP Victus 15-fa2082wm i5-13420H 16GB")
        got = borrow(target, ad("HP Victus 15-fa2082wm i5-13420H 8GB", "a"))
        assert got is target

    def test_the_cpu_fills_in_what_the_ad_says(self):
        target = ad("HP 15-fd0127dx i7/16GB/512GB")
        assert target.parsed_specs.cpu.normalized_name == "Intel Core i7"
        got = borrow(target, ad("HP 15-fd0127dx Core i7-1355U", "a"), ad("HP 15-fd0127dx i7-1355U 8GB", "b"))
        assert got.parsed_specs.cpu.normalized_name == "Intel Core i7-1355U"
        assert got.parsed_specs.cpu.inferred_from == "2 other ads for the HP 15-fd0127dx"


class TestMemorySticks:
    def test_another_ad_for_the_code_tells_them(self):
        code = "Lenovo IdeaPad Slim 3 83K101N2HV i5-13420H 16GB"
        other = ad(code, "o", description="16 GB DDR5 (1x16GB)")
        got = borrow(ad(code + " novo"), other).parsed_specs
        assert (got.ram_channels, got.ram_channels_from) == (1, "another ad for the Lenovo 83K101N2HV")
        # Not for another memory size, nor from ads that disagree, nor from one that borrowed it.
        assert borrow(ad(code.replace("16GB", "32GB")), other).parsed_specs.ram_channels is None
        assert borrow(ad(code + " novo"), other, ad(code, "p", description="2x8GB")).parsed_specs.ram_channels is None
        assert borrow(ad(code + " novo"), borrow(ad(code, "q"), other)).parsed_specs.ram_channels is None


class TestModelLines:
    LINE = [
        ("Lenovo IdeaPad Slim 3 15IRH10 i5-13420H 16GB", "a"),
        ("LENOVO IdeaPad Slim 3 15IRH10 Core i5-13420H 8GB", "b"),
        ("Lenovo IdeaPad Slim 3 15IRH10 i5-13420H 24GB", "c"),
        ("Lenovo IdeaPad Slim 3 15IRH10 i7-13620H 16GB", "d"),
        ("Lenovo IdeaPad Slim 3 15IRH10 Core i7-13620H 32GB", "e"),
    ]

    def others(self) -> list[Listing]:
        return [ad(title, listing_id) for title, listing_id in self.LINE]

    def test_the_cpu_most_of_its_ads_name_is_assumed(self):
        target = ad("Lenovo IdeaPad Slim 3 15IRH10 16GB 512GB")
        got = borrow(target, *self.others())
        cpu = got.parsed_specs.cpu
        assert (cpu.normalized_name, cpu.inferred_exact) == ("Intel Core i5-13420H", False)
        assert cpu.inferred_from == "3 of 5 other ads for the Lenovo 15IRH10"
        gain = spec_confidence(got.parsed_specs, 1000.0) - spec_confidence(target.parsed_specs, 1000.0)
        assert got.confidence == round(target.confidence + gain - LINE_CONFIDENCE_COST, 2)

    def test_what_the_ad_says_narrows_the_choice(self):
        got = borrow(ad("Lenovo IdeaPad Slim 3 15IRH10 Intel Core i7 16GB"), *self.others())
        cpu = got.parsed_specs.cpu
        assert (cpu.normalized_name, cpu.inferred_from) == (
            "Intel Core i7-13620H", "2 of 2 other ads for the Lenovo 15IRH10")

    def test_nothing_against_what_the_ad_says(self):
        target = ad("Lenovo IdeaPad Slim 3 15IRH10 Ryzen 5 16GB")
        assert borrow(target, *self.others()) is target

    def test_no_cpu_without_a_majority(self):
        target = ad("Dell Pro 15 Essential PV15250 16GB")
        others = [ad(f"Dell Pro 15 Essential PV15250 {cpu}", str(i))
                  for i, cpu in enumerate(["i5-1334U", "i5-1334U", "Core 3 100U", "Core 5 120U", "i7-1355U"])]
        assert borrow(target, *others) is target

    def test_one_ad_is_not_enough(self):
        target = ad("Lenovo IdeaPad Slim 3 15AMN8 8GB")
        assert borrow(target, ad("Lenovo IdeaPad Slim 3 15AMN8 Ryzen 5 7520U", "a")) is target

    def test_macbook_neo(self):
        got = borrow(ad("Apple MacBook Neo 512GB 8GB Silver 13\""),
                     ad("APPLE MacBook Neo 13\" A18 Pro 6C CPU", "a"), ad("MacBook Neo A18 Pro 256GB", "b"))
        assert got.parsed_specs.cpu.normalized_name == "Apple A18 Pro"
        assert got.parsed_specs.gpu.normalized_name == "Apple A18 Pro GPU"


class TestEvidence:
    def test_borrowed_hardware_is_not_evidence(self):
        named = ad("HP ProBook 4 G1i 14 B9YX6ET Core Ultra 5 225U", "a")
        borrowed = borrow(ad("HP ProBook 4 G1i 14 B9YX6ET 16GB", "b"), named)
        evidence = ModelEvidence.gather([named, borrowed])
        assert evidence.cpus["hp probook 4 g1i"] == {"Intel Core Ultra 5 225U": 1}
        assert evidence.cpus["hp b9yx6et"] == {"Intel Core Ultra 5 225U": 1}

    def test_accessories_neither_lend_nor_borrow(self):
        part = ad("HP ProBook 4 G1i 14 B9YX6ET Core Ultra 5 225U", "a", is_accessory_or_parts=True)
        target = ad("HP ProBook 4 G1i 14 B9YX6ET 16GB")
        assert borrow(target, part) is target
        assert borrow(part.model_copy(update={"parsed_specs": target.parsed_specs}), part).parsed_specs.cpu.model is None

    def test_an_ad_that_names_its_cpu_is_left_alone(self):
        target = ad("HP ProBook 4 G1i 14 B9YX6ET Core 5 120U")
        assert borrow(target, ad("HP ProBook 4 G1i 14 B9YX6ET Core Ultra 5 225U", "a")) is target
