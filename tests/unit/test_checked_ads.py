"""200 real ads (December 2026) and what a person reads in them.

Personal data (phone numbers, addresses, links) was left out. ``is`` holds what
the ad says; a part a person cannot tell either is not listed. The parser may
miss or misread only the parts in ``KNOWN_MISTAKES``: a change that fixes one
takes it out, one that adds one has to be right about the other ads.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.models.domain import Listing
from src.services.catalog_check import check_against_maker, maker_specs
from src.services.listing_parser import parse_specs

ADS = json.loads((Path(__file__).parents[1] / "fixtures" / "checked_ads.json").read_text(encoding="utf-8"))
#: (start of the title, part) -> what is read instead; None: nothing.
KNOWN_MISTAKES = {
    ("Laptop ASUS Vivobook 15 15 6 FHD", "screen_inches"): None,  # "15 6"
    ("HP 250R G10 I5/8/512/3g garanc15,6 FHD", "screen_inches"): None,
    ("Narucivanje Laptopa po zelji", "cpu"): "AMD Ryzen",  # orders taken, no laptop
    ("Laptop HP Elitebook 8 G1i 16 U7", "cpu"): "Intel Core Ultra 7",  # "Procesor dodatno - 256V"
    ("Laptop HP Elitebook 8 G1i 16 U7", "gpu"): "Intel Arc Graphics",
    ("HP laptop Chromebook 14\" MediaTek", "storage_gb"): None,  # "4GB 64GB"
    ("ASUS ROG G750JZ", "storage_gb"): 1024,  # "1TB SSD" is an SSD and an HDD
}


def read(ad: dict) -> dict:
    now = datetime.now(timezone.utc)
    specs = parse_specs(ad["title"], ad.get("description"), ad.get("attributes", {}))
    listing = Listing(
        listing_id="1", source="olx_ba", title=ad["title"], price=1, currency="BAM",
        description=ad.get("description"), raw_attributes=ad.get("attributes", {}),
        parsed_specs=specs, first_seen_at=now, last_seen_at=now,
    )
    maker = maker_specs(listing, {})  # Apple's; no catalog is asked
    if maker is not None:
        specs = check_against_maker(listing, *maker, scores=None, missing_costs={}).parsed_specs
    return {
        "cpu": specs.cpu.normalized_name, "gpu": specs.gpu.normalized_name,
        "ram_gb": specs.ram_gb, "ram_type": specs.ram_type,
        "storage_gb": specs.storage_gb, "storage_type": specs.storage_type,
        "screen_inches": specs.screen_size_inches, "faults": sorted(specs.faults),
    }


def same(part: str, a, b) -> bool:
    if part == "screen_inches" and a and b:
        return abs(a - b) < 0.7  # 13" and 13.6" name one screen
    return a == b


def test_there_are_200_ads_without_contacts():
    assert len(ADS) == 200
    text = json.dumps(ADS, ensure_ascii=False)
    assert not [w for w in ("http", "@", "+387", "viber") if w in text.lower()]


@pytest.mark.parametrize("ad", ADS, ids=lambda ad: ad["title"][:40])
def test_reads_what_a_person_reads(ad):
    got = read(ad)
    mistakes = {part: got[part] for part, right in ad["is"].items() if not same(part, got[part], right)}
    known = {part: value for (title, part), value in KNOWN_MISTAKES.items() if ad["title"].startswith(title)}
    assert mistakes == known
