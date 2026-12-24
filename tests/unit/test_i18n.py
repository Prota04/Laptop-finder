"""The dashboard, the alerts and the digest in English and Serbian."""

from __future__ import annotations

import ast
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
from httpx import ASGITransport, AsyncClient
from jinja2 import nodes
from pydantic import ValidationError

from src.config import WEEKDAYS, AppConfig, load_config
from src.services import digest, model_inference
from src.services.catalog_check import CATALOG_NAMES
from src.services.profile_builder import LIMITS, NEEDS, SIZES, USES, Answers, build
from src.services.profile_builder import STEPS as HELPER_STEPS
from src.services.profile_presets import PRESETS, make_profile
from src.services.profile_preview import _UNSAID
from src.services.run_progress import STEPS
from src.services.scoring_engine import ScoringEngine
from src.utils import i18n
from src.utils.formatters import format_age, format_deal_digest, format_notification_message
from src.utils.i18n import _, number, plural, stored_text
from src.utils.places import selection_label
from src.utils.serbian import PLURALS, STORED, TEXTS
from src.web.app import SCRIPT_TEXTS, TEMPLATES_DIR, create_app
from src.web.catalog import AGES, CONDITIONS, GRAPHICS, RAM_BUCKETS
from src.web.presenters import COMPONENT_LABELS, MODE_LABELS, score_notes
from src.web.routes.profile_picker import CHANGES

from tests.unit.test_notification_service import make_candidate
from tests.unit.test_web import PROFILE, app, config, storage  # noqa: F401 — fixtures

SRC = Path(i18n.__file__).resolve().parents[1]


@pytest.fixture()
def serbian():
    i18n.use("sr")


def names_in(template: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", template))


# --------------------------------------------------------------------------- #
# Every text has its Serbian
# --------------------------------------------------------------------------- #


def python_calls():
    """(where, function, its text arguments) of each ``_()`` and ``plural()`` in the code."""
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if name in ("_", "plural"):
                    texts = [a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
                    yield f"{path.name}:{node.lineno}", name, texts


def template_calls():
    env = create_app(storage=None).state.templates.env
    for path in TEMPLATES_DIR.glob("*.html"):
        for call in env.parse(path.read_text(encoding="utf-8")).find_all(nodes.Call):
            if isinstance(call.node, nodes.Name) and call.node.name in ("_", "plural"):
                texts = [a.value for a in call.args if isinstance(a, nodes.Const) and isinstance(a.value, str)]
                yield f"{path.name}:{call.lineno}", call.node.name, texts


def test_every_text_in_the_code_and_templates_has_its_serbian():
    missing = []
    for where, function, texts in [*python_calls(), *template_calls()]:
        if function == "plural":
            if texts and texts[-1] not in PLURALS:
                missing.append((where, texts[-1]))
        else:
            missing += [(where, text) for text in texts if text not in TEXTS]
    assert missing == []


def test_every_label_from_a_table_has_its_serbian():
    labels = [
        *SCRIPT_TEXTS, *COMPONENT_LABELS.values(), *MODE_LABELS.values(), "Starting",
        *(label for _key, label in (*STEPS, *RAM_BUCKETS, *GRAPHICS, *CONDITIONS, *AGES)),
        *(text for u in USES for text in (u.label, u.hint, u.name, *(k.label for k in u.kinds))),
        *(label for _key, label in (*NEEDS, *SIZES)), *(limit.label for limit in LIMITS),
        *CHANGES.values(), *_UNSAID.values(), *(label for _key, label, _weight in HELPER_STEPS),
        *(text for p in PRESETS for text in (p.name, p.summary)),
        *(day.capitalize() for day in WEEKDAYS),
        *(f"{datetime(2026, month, 1):%B}" for month in range(1, 13)),
    ]
    assert [text for text in labels if text not in TEXTS] == []


def test_a_translation_uses_only_the_values_its_text_has():
    for english, serbian_text in [*TEXTS.items(), *PLURALS.items(), *STORED.items()]:
        for form in serbian_text if isinstance(serbian_text, tuple) else (serbian_text,):
            assert names_in(form) <= names_in(english), english


def test_every_sentence_the_scoring_engine_stores_has_its_serbian(serbian):
    """Each sentence those methods can add, with "12" for the values in it."""
    tree = ast.parse((SRC / "services" / "scoring_engine.py").read_text(encoding="utf-8"))
    methods = [n for n in ast.walk(tree) if getattr(n, "name", "") in ("_combine", "_explain")]
    found = 0
    for call in (c for method in methods for c in ast.walk(method) if isinstance(c, ast.Call)):
        if ast.unparse(call.func) not in ("why.append", "reasons.append"):
            continue
        text = call.args[0]
        sample = "".join(
            part.value if isinstance(part, ast.Constant)
            else "taken from" if ast.unparse(part.value) == "how" else " 12"
            for part in (text.values if isinstance(text, ast.JoinedStr) else [text])
        )
        for sentence in i18n.sentences(sample):
            found += 1
            assert stored_text(sentence) != sentence, sentence
    assert found > 25


def test_where_hardware_was_taken_from_has_its_serbian(serbian):
    # The names model_inference builds, and the catalogs'.
    source = Path(model_inference.__file__).read_text(encoding="utf-8")
    assert "{votes} of {total} other ads" in source and "'another ad' if votes == 1" in source
    for origin in ("another ad", "2 other ads", "3 of 5 other ads", *CATALOG_NAMES.values()):
        text = stored_text(f"{origin} for the HP 250 G8")
        assert text.endswith(" za HP 250 G8"), origin
    assert stored_text("2 other ads for the HP 250 G8") == "2 druga oglasa za HP 250 G8"
    assert stored_text("its model code G614PR") == "oznaka modela G614PR"


# --------------------------------------------------------------------------- #
# The words themselves
# --------------------------------------------------------------------------- #


def test_the_languages_the_config_accepts_are_the_ones_there_are():
    assert set(get_args(AppConfig.model_fields["language"].annotation)) == set(i18n.LANGUAGES)


def test_english_until_another_language_is_chosen():
    assert _("Deals") == "Deals" and _("Score for {profile}", profile="{x}") == "Score for {x}"
    i18n.use("sr")
    assert _("Deals") == "Ponude" and _("No such text {n}", n=1) == "No such text 1"
    i18n.use("xx")
    assert i18n.language() == "en"


@pytest.mark.parametrize(
    ("n", "text"),
    [(0, "0 rezultata"), (1, "1 rezultat"), (2, "2 rezultata"), (5, "5 rezultata"), (11, "11 rezultata"),
     (21, "21 rezultat"), (101, "101 rezultat"), (111, "111 rezultata")],
)
def test_serbian_counts(serbian, n, text):
    assert plural(n, "Show {n} result", "Show {n} results") == f"Prikaži {text}"


def test_the_three_forms_of_a_count(serbian):
    assert [plural(n, "{n} minute ago", "{n} minutes ago") for n in (21, 3, 13)] == [
        "prije 21 minutu", "prije 3 minute", "prije 13 minuta",
    ]


def test_thousands_never_read_as_decimals():
    assert number(1500) == "1,500"
    i18n.use("sr")
    assert number(1500) == "1\u00a0500" and number(900.0) == "900"


def test_a_long_list_of_places():
    names = ["Tuzla", "Lukavac", "Živinice", "Banovići"]
    assert selection_label(names) == "Tuzla, Lukavac and 2 more"
    i18n.use("sr")
    assert selection_label(names) == "Tuzla, Lukavac i još 2"
    assert selection_label([]) == "Cijela Bosna i Hercegovina"


# --------------------------------------------------------------------------- #
# Stored explanations
# --------------------------------------------------------------------------- #

EXPLANATION = (
    "Strong price: 409 EUR is 37% below what ads with similar hardware ask (about 650 EUR). "
    "CPU not named in the ad: Intel Core i5-1135G7, assumed from 11 of 21 other ads for the HP 250 G8. "
    "CPU score is acceptable according to the benchmark table. "
    "Memory: the ad says 16 GB, Icecat's catalog for the HP 250 G8 says 8 GB. The worse counts, and "
    "confidence is lower. 16 GB DDR4 RAM meets the requirement comfortably. "
    "Located in Lukavac, 14 km from Tuzla."
)


def test_a_stored_explanation_is_translated_when_shown(serbian):
    assert stored_text(EXPLANATION) == (
        "Odlična cijena: 409 EUR je 37% ispod cijene oglasa sa sličnim hardverom (oko 650 EUR). "
        "Procesor nije naveden u oglasu: Intel Core i5-1135G7 (pretpostavka, izvor: 11 od 21 drugih "
        "oglasa za HP 250 G8). Ocjena procesora je prihvatljiva prema tabeli benchmarka. "
        "Memorija: u oglasu 16 GB, Icecat katalog za HP 250 G8: 8 GB. Računa se slabije, a pouzdanost "
        "je niža. 16 GB DDR4 RAM-a je više nego dovoljno. Lokacija: Lukavac, 14 km od mjesta Tuzla."
    )


@pytest.mark.parametrize(
    ("warning", "text"),
    [
        ("19 alert(s) over the per-run cap of 5; held for the next check",
         "19 obavještenja preko ograničenja od 5 po provjeri; čeka sljedeću provjeru"),
        ("telegram could not deliver olx_ba:81", "telegram: obavještenje nije isporučeno za olx_ba:81"),
        ("between checks: olx_ba: 3 ad page(s) could not be read",
         "između provjera: olx_ba: 3 stranice oglasa nisu pročitane"),
        ("inactive sweep failed for 'olx_ba': disk I/O error", "inactive sweep failed for 'olx_ba': disk I/O error"),
    ],
)
def test_the_usual_run_warnings(serbian, warning, text):
    assert stored_text(warning) == text


def test_a_sentence_without_a_translation_stays_english(serbian):
    assert stored_text("Something new. Listing is recent.") == "Something new. Oglas je nov."
    assert stored_text(None) == ""


def test_score_notes_keep_their_levels_in_serbian():
    english = score_notes(EXPLANATION, 0.8)
    i18n.use("sr")
    translated = score_notes(EXPLANATION, 0.8)
    assert [level for level, _text in translated] == [level for level, _text in english]
    assert translated[0] == ("ok", stored_text(i18n.sentences(EXPLANATION)[0]))


# --------------------------------------------------------------------------- #
# Alerts and the digest
# --------------------------------------------------------------------------- #


def test_an_alert_in_serbian(serbian):
    cand = make_candidate("price_drop", score=88.4)
    cand.reason_summary = (
        "price dropped 10.0% (was ~500 EUR); score 88.4 >= 75, held over from an earlier check. Listing is recent."
    )
    message = format_notification_message(cand)
    assert message.startswith("Pad cijene\n")
    for shown in (
        "Cijena: 750 BAM", "Ocjena ponude: 88.4/100", "Događaj: pad cijene", "Lokacija: Sarajevo",
        "Razlog: cijena je pala 10.0% (bila je ~500 EUR); ocjena 88.4 >= 75, zadržano od ranije provjere. Oglas je nov.",
    ):
        assert shown in message, shown


def test_the_digest_in_serbian(serbian):
    listing = SimpleNamespace(
        title="HP 250 G8", price=600.0, currency="BAM", location="Lukavac", url="https://olx.ba/artikal/1",
        posted_at=datetime(2026, 12, 13, 8, tzinfo=timezone.utc),
    )
    section = digest.DigestSection("Posao", [SimpleNamespace(listing=listing, final_score=81.2, distance_km=14.0)])
    text = format_deal_digest(
        [section, digest.DigestSection("Gaming")],
        frequency="weekly", when=datetime(2026, 12, 15, 8, tzinfo=timezone.utc),
    )
    assert "Sedmični sažetak" in text and "\nUtorak, 15. decembra 2026.\n" in text
    assert "Lukavac, udaljeno 14 km · objavljeno prije 2 dana" in text
    assert "Trenutno nijedan oglas ne odgovara ovom profilu." in text


def test_times_and_ages_in_serbian(serbian):
    now = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
    assert digest.when_text(now) == "ponedjeljak, 14. decembra u 08:00"
    assert format_age(now, now) == "upravo sada"


# --------------------------------------------------------------------------- #
# Premade profiles
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("preset", PRESETS, ids=lambda p: p.key)
def test_a_premade_profile_scores_the_same_in_either_language(preset):
    english = make_profile(preset)
    i18n.use("sr")
    serbian_profile = make_profile(preset)
    assert serbian_profile.name == TEXTS[preset.name]
    assert ScoringEngine._resolve_use_case(serbian_profile) == ScoringEngine._resolve_use_case(english)
    same = {"name", "description"}
    assert serbian_profile.model_dump(exclude=same) == english.model_dump(exclude=same)


def test_a_profile_made_from_answers_is_the_same_in_either_language():
    answers = Answers(uses=("programming", "creative"), budget=1500)
    english = build(answers)
    i18n.use("sr")
    serbian_profile = build(answers)
    assert serbian_profile.name == "Programiranje + Foto i video (do 1500 BAM)"
    assert serbian_profile.description == "Namjena: Programiranje, Obrada fotografija i videa."
    same = {"name", "description"}
    assert serbian_profile.model_dump(exclude=same) == english.model_dump(exclude=same)


# --------------------------------------------------------------------------- #
# The dashboard
# --------------------------------------------------------------------------- #

PAGES = [
    "/", "/deals", "/deals?confident=1&min_score=99", "/deals?ram=12-16&age=7&price_min=100&storage_min=256",
    "/deals/olx_ba/L1", "/deals/olx_ba/L2", "/deals/olx_ba/none", "/deals/compare?id=olx_ba/L1&id=olx_ba/L2",
    "/deals/compare", "/profiles", "/profiles/choose", "/profiles/choose?use=gaming&use=office&budget=1500&cheapest=on",
    "/profiles/choose?use=gaming&budget=1500&present_cpu=i7-8750h&size=small&make=hp&was=use%3Dany%26budget%3D500",
    "/profiles/choose?use=&budget=x", "/profiles/premade", "/logs", "/settings", "/settings/general",
    "/settings/profiles", "/settings/profiles/new", f"/settings/profiles/{PROFILE}/edit",
]


@pytest.fixture()
def client(app):  # noqa: F811
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://dashboard.test", follow_redirects=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("page", PAGES)
async def test_a_page_in_serbian_asks_for_no_text_it_lacks(client, monkeypatch, page):
    asked: list[str] = []

    class Noting(dict):
        def get(self, key, default=None):
            if key not in self:
                asked.append(key)
            return super().get(key, default)

    monkeypatch.setattr(i18n, "TEXTS", Noting(TEXTS))
    monkeypatch.setattr(i18n, "PLURALS", Noting(PLURALS))
    i18n.use("sr")
    r = await client.get(page)
    assert '<html lang="sr-Latn">' in r.text and "Podešavanja" in r.text
    assert asked == []


@pytest.mark.asyncio
async def test_the_scripts_get_their_texts(client, serbian):
    page = (await client.get("/")).text
    texts = json.loads(re.search(r'id="texts">(.*?)</script>', page, re.S).group(1))
    assert texts["Run Check"] == "Pokreni provjeru" and set(texts) == set(SCRIPT_TEXTS)
    static = SRC / "web" / "static"
    scripts = (static / "check-progress.js").read_text() + (static / "location-picker.js").read_text()
    for text in SCRIPT_TEXTS:
        assert text in scripts, text


@pytest.mark.asyncio
async def test_choosing_the_language_in_the_settings(storage, base_config_dict, write_config):  # noqa: F811
    path = write_config(base_config_dict)
    app = create_app(storage=storage, config=load_config(path), config_path=path)  # noqa: F811
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://dashboard.test", follow_redirects=True
    ) as c:
        assert '<option value="en" lang="en" selected>English</option>' in (await c.get("/settings/general")).text

        r = await c.post("/settings/general", data={"language": "de"})
        assert r.status_code == 422 and "Unknown language." in r.text

        r = await c.post("/settings/general", data={"language": "sr"})
        assert r.status_code == 200 and "Opšta podešavanja su sačuvana." in r.text
        assert json.loads(path.read_text(encoding="utf-8"))["language"] == "sr"
        assert "<td>Srpski</td>" in (await c.get("/settings")).text

        r = await c.post("/settings/general", data={"language": "en"})
        assert "General settings saved successfully." in r.text


def test_the_config_names_a_known_language(base_config_dict):
    assert AppConfig.model_validate(base_config_dict).language == "en"
    with pytest.raises(ValidationError):
        AppConfig.model_validate({**base_config_dict, "language": "bs"})


def test_the_old_explanation_language_is_ignored(base_config_dict):
    base_config_dict["scoring"]["explanation_language"] = "bs"
    cfg = AppConfig.model_validate(base_config_dict)
    assert cfg.language == "en" and "explanation_language" not in cfg.scoring.model_dump()
