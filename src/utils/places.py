"""Places in Bosnia and Herzegovina as OLX.ba lists them, and distances between them.

The table below copies OLX's own city list (``https://api.olx.ba/cities``,
taken on 2026-12-11): each city's OLX id, the canton or region it belongs to,
its entity and the map position OLX gives it. The rebuilt OLX site sends only
the city id with each search result, so the adapter names the place from here.

A *place* is what the user types as their location, and what an ad's location
text is matched against:

* a city or municipality ("Tuzla", "Sarajevo - Centar"),
* a town split into municipalities ("Sarajevo" = its four "Sarajevo - …"),
* a canton or region ("Kanton Sarajevo", "Regija Banja Luka"),
* an entity ("Republika Srpska", "FBiH").

Matching ignores case, diacritics and hyphens. Distances are straight-line
kilometres between map positions, not road distances.
"""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass
from functools import lru_cache

from .i18n import _


@dataclass(frozen=True)
class City:
    olx_id: int
    name: str
    region: str
    entity: str
    lat: float
    lon: float


@dataclass(frozen=True)
class Place:
    """Somewhere the user can name: one city or a group of them."""

    name: str
    kind: str  # "city" | "town" | "region" | "entity"
    lat: float
    lon: float
    city_ids: frozenset[int]
    #: How far the farthest city of the place lies from its centre.
    extent_km: float

    def contains(self, other: "Place") -> bool:
        return other.city_ids <= self.city_ids


ENTITY_NAMES = {
    "FBiH": ("Federacija BiH", "Federacija Bosne i Hercegovine"),
    "RS": ("Republika Srpska",),
    "BD": ("Brčko Distrikt",),
}

CITIES: tuple[City, ...] = (
    # Unsko-sanski kanton
    City(3, 'Bihać', 'Unsko-sanski kanton', 'FBiH', 44.81466, 15.86896),
    City(82, 'Bosanska Krupa', 'Unsko-sanski kanton', 'FBiH', 44.88244, 16.1577),
    City(4, 'Bosanski Petrovac', 'Unsko-sanski kanton', 'FBiH', 44.55437, 16.3687),
    City(7, 'Bužim', 'Unsko-sanski kanton', 'FBiH', 45.06214, 16.03115),
    City(8, 'Cazin', 'Unsko-sanski kanton', 'FBiH', 44.96653, 15.9423),
    City(93, 'Ključ', 'Unsko-sanski kanton', 'FBiH', 44.53334, 16.7762),
    City(32, 'Sanski Most', 'Unsko-sanski kanton', 'FBiH', 44.76519, 16.66568),
    City(104, 'Velika Kladuša', 'Unsko-sanski kanton', 'FBiH', 45.18433, 15.80693),
    # Posavski kanton
    City(86, 'Domaljevac-Šamac', 'Posavski kanton', 'FBiH', 45.05948, 18.58374),
    City(28, 'Odžak', 'Posavski kanton', 'FBiH', 45.01208, 18.32612),
    City(98, 'Orašje', 'Posavski kanton', 'FBiH', 45.03428, 18.69433),
    # Tuzlanski kanton
    City(2, 'Banovići', 'Tuzlanski kanton', 'FBiH', 44.40888, 18.52924),
    City(106, 'Čelić', 'Tuzlanski kanton', 'FBiH', 44.72251, 18.82),
    City(85, 'Doboj Istok', 'Tuzlanski kanton', 'FBiH', 44.72756, 18.18577),
    City(15, 'Gračanica', 'Tuzlanski kanton', 'FBiH', 44.70434, 18.31011),
    City(89, 'Gradačac', 'Tuzlanski kanton', 'FBiH', 44.87815, 18.42548),
    City(92, 'Kalesija', 'Tuzlanski kanton', 'FBiH', 44.44299, 18.87568),
    City(21, 'Kladanj', 'Tuzlanski kanton', 'FBiH', 44.22522, 18.69407),
    City(25, 'Lukavac', 'Tuzlanski kanton', 'FBiH', 44.53441, 18.53253),
    City(100, 'Sapna', 'Tuzlanski kanton', 'FBiH', 44.49166, 19.00273),
    City(33, 'Srebrenik', 'Tuzlanski kanton', 'FBiH', 44.7049, 18.49127),
    City(34, 'Teočak', 'Tuzlanski kanton', 'FBiH', 44.60171, 18.98079),
    City(37, 'Tuzla', 'Tuzlanski kanton', 'FBiH', 44.53911, 18.67519),
    City(44, 'Živinice', 'Tuzlanski kanton', 'FBiH', 44.45157, 18.65013),
    # Zeničko-dobojski kanton
    City(83, 'Breza', 'Zeničko-dobojski kanton', 'FBiH', 44.01829, 18.26087),
    City(9, 'Doboj Jug', 'Zeničko-dobojski kanton', 'FBiH', 44.69569, 18.05153),
    City(19, 'Kakanj', 'Zeničko-dobojski kanton', 'FBiH', 44.12857, 18.11841),
    City(96, 'Maglaj', 'Zeničko-dobojski kanton', 'FBiH', 44.54683, 18.10116),
    City(29, 'Olovo', 'Zeničko-dobojski kanton', 'FBiH', 44.1269, 18.58023),
    City(35, 'Tešanj', 'Zeničko-dobojski kanton', 'FBiH', 44.61338, 17.98625),
    City(103, 'Usora', 'Zeničko-dobojski kanton', 'FBiH', 44.67025, 18.00086),
    City(38, 'Vareš', 'Zeničko-dobojski kanton', 'FBiH', 44.16337, 18.32854),
    City(39, 'Visoko', 'Zeničko-dobojski kanton', 'FBiH', 43.9895, 18.18164),
    City(41, 'Zavidovići', 'Zeničko-dobojski kanton', 'FBiH', 44.43887, 18.14582),
    City(42, 'Zenica', 'Zeničko-dobojski kanton', 'FBiH', 44.19983, 17.9093),
    City(107, 'Žepče', 'Zeničko-dobojski kanton', 'FBiH', 44.42396, 18.0379),
    # Bosansko-podrinjski kanton
    City(88, 'Goražde', 'Bosansko-podrinjski kanton', 'FBiH', 43.66844, 18.97593),
    City(81, 'Ustikolina', 'Bosansko-podrinjski kanton', 'FBiH', 43.58213, 18.79177),
    # Srednjobosanski kanton
    City(6, 'Bugojno', 'Srednjobosanski kanton', 'FBiH', 44.05585, 17.4509),
    City(84, 'Busovača', 'Srednjobosanski kanton', 'FBiH', 44.09848, 17.87913),
    City(10, 'Dobretići', 'Srednjobosanski kanton', 'FBiH', 44.37427, 17.4162),
    City(11, 'Donji Vakuf', 'Srednjobosanski kanton', 'FBiH', 44.14449, 17.395),
    City(12, 'Fojnica', 'Srednjobosanski kanton', 'FBiH', 43.96344, 17.89902),
    City(14, 'Gornji Vakuf-Uskoplje', 'Srednjobosanski kanton', 'FBiH', 43.93857, 17.5853),
    City(91, 'Jajce', 'Srednjobosanski kanton', 'FBiH', 44.33933, 17.27105),
    City(20, 'Kiseljak', 'Srednjobosanski kanton', 'FBiH', 43.94317, 18.07747),
    City(94, 'Kreševo', 'Srednjobosanski kanton', 'FBiH', 43.86574, 18.04217),
    City(97, 'Novi Travnik', 'Srednjobosanski kanton', 'FBiH', 44.17075, 17.65765),
    City(36, 'Travnik', 'Srednjobosanski kanton', 'FBiH', 44.22595, 17.66617),
    City(40, 'Vitez', 'Srednjobosanski kanton', 'FBiH', 44.15041, 17.79146),
    # Hercegovačko-neretvanski kanton
    City(48, 'Čapljina', 'Hercegovačko-neretvanski kanton', 'FBiH', 43.11335, 17.70504),
    City(43, 'Čitluk', 'Hercegovačko-neretvanski kanton', 'FBiH', 43.22672, 17.69633),
    City(18, 'Jablanica', 'Hercegovačko-neretvanski kanton', 'FBiH', 43.66175, 17.76185),
    City(22, 'Konjic', 'Hercegovačko-neretvanski kanton', 'FBiH', 43.65467, 17.96273),
    City(26, 'Mostar', 'Hercegovačko-neretvanski kanton', 'FBiH', 43.345, 17.80936),
    City(27, 'Neum', 'Hercegovačko-neretvanski kanton', 'FBiH', 42.92612, 17.61581),
    City(99, 'Prozor', 'Hercegovačko-neretvanski kanton', 'FBiH', 43.82215, 17.60911),
    City(31, 'Ravno', 'Hercegovačko-neretvanski kanton', 'FBiH', 42.88731, 17.96459),
    City(101, 'Stolac', 'Hercegovačko-neretvanski kanton', 'FBiH', 43.08219, 17.95655),
    # Zapadnohercegovački kanton
    City(16, 'Grude', 'Zapadnohercegovački kanton', 'FBiH', 43.3712, 17.41515),
    City(95, 'Ljubuški', 'Zapadnohercegovački kanton', 'FBiH', 43.1963, 17.54479),
    City(30, 'Posušje', 'Zapadnohercegovački kanton', 'FBiH', 43.47123, 17.32713),
    City(136, 'Široki Brijeg', 'Zapadnohercegovački kanton', 'FBiH', 43.38259, 17.59413),
    # Kanton Sarajevo
    City(90, 'Hadžići', 'Kanton Sarajevo', 'FBiH', 43.82233, 18.20315),
    City(80, 'Ilidža', 'Kanton Sarajevo', 'FBiH', 43.83062, 18.30774),
    City(17, 'Ilijaš', 'Kanton Sarajevo', 'FBiH', 43.95645, 18.26616),
    City(133, 'Sarajevo - Centar', 'Kanton Sarajevo', 'FBiH', 43.85547, 18.40862),
    City(132, 'Sarajevo - Novi Grad', 'Kanton Sarajevo', 'FBiH', 43.84638, 18.35638),
    City(131, 'Sarajevo - Novo Sarajevo', 'Kanton Sarajevo', 'FBiH', 43.85889, 18.39958),
    City(130, 'Sarajevo - Stari Grad', 'Kanton Sarajevo', 'FBiH', 43.85922, 18.43332),
    City(139, 'Trnovo', 'Kanton Sarajevo', 'FBiH', 43.66548, 18.44651),
    City(105, 'Vogošća', 'Kanton Sarajevo', 'FBiH', 43.90149, 18.34337),
    # Kanton 10
    City(5, 'Bosansko Grahovo', 'Kanton 10', 'FBiH', 44.17949, 16.364),
    City(87, 'Drvar', 'Kanton 10', 'FBiH', 44.3742, 16.38368),
    City(13, 'Glamoč', 'Kanton 10', 'FBiH', 44.04704, 16.84936),
    City(23, 'Kupres', 'Kanton 10', 'FBiH', 43.99276, 17.27747),
    City(24, 'Livno', 'Kanton 10', 'FBiH', 43.82591, 17.00424),
    City(102, 'Tomislavgrad', 'Kanton 10', 'FBiH', 43.71692, 17.22783),
    # Regija Prijedor
    City(66, 'Kostajnica', 'Regija Prijedor', 'RS', 45.21871, 16.54632),
    City(65, 'Kozarska Dubica', 'Regija Prijedor', 'RS', 45.18133, 16.80873),
    City(64, 'Krupa na Uni', 'Regija Prijedor', 'RS', 44.90384, 16.29573),
    City(128, 'Novi Grad', 'Regija Prijedor', 'RS', 45.04899, 16.37765),
    City(129, 'Oštra Luka', 'Regija Prijedor', 'RS', 44.99935, 18.58584),
    City(56, 'Prijedor', 'Regija Prijedor', 'RS', 44.9805, 16.71312),
    # Regija Bijeljina
    City(77, 'Bijeljina', 'Regija Bijeljina', 'RS', 44.75685, 19.21566),
    City(126, 'Bratunac', 'Regija Bijeljina', 'RS', 44.185, 19.33218),
    City(117, 'Lopare', 'Regija Bijeljina', 'RS', 44.63565, 18.84411),
    City(62, 'Milići', 'Regija Bijeljina', 'RS', 44.16794, 19.08006),
    City(59, 'Osmaci', 'Regija Bijeljina', 'RS', 44.39069, 18.89891),
    City(46, 'Šekovići', 'Regija Bijeljina', 'RS', 44.29781, 18.85238),
    City(112, 'Srebrenica', 'Regija Bijeljina', 'RS', 44.10378, 19.29885),
    City(51, 'Ugljevik', 'Regija Bijeljina', 'RS', 44.69305, 18.9946),
    City(50, 'Vlasenica', 'Regija Bijeljina', 'RS', 44.18248, 18.94125),
    City(49, 'Zvornik', 'Regija Bijeljina', 'RS', 44.38541, 19.10277),
    # Regija Trebinje
    City(127, 'Berkovići', 'Regija Trebinje', 'RS', 43.09453, 18.16914),
    City(78, 'Bileća', 'Regija Trebinje', 'RS', 42.87485, 18.42798),
    City(109, 'Čajniče', 'Regija Trebinje', 'RS', 43.55682, 19.07154),
    City(124, 'Foča', 'Regija Trebinje', 'RS', 43.50586, 18.77439),
    City(73, 'Gacko', 'Regija Trebinje', 'RS', 43.16641, 18.5358),
    City(70, 'Istočni Mostar', 'Regija Trebinje', 'RS', 43.40879, 17.99999),
    City(120, 'Kalinovik', 'Regija Trebinje', 'RS', 43.50431, 18.44672),
    City(63, 'Ljubinje', 'Regija Trebinje', 'RS', 42.95154, 18.08992),
    City(60, 'Nevesinje', 'Regija Trebinje', 'RS', 43.25823, 18.11328),
    City(115, 'Novo Goražde', 'Regija Trebinje', 'RS', 43.67818, 19.02279),
    City(111, 'Trebinje', 'Regija Trebinje', 'RS', 42.70999, 18.34457),
    # Regija Doboj
    City(76, 'Brod', 'Regija Doboj', 'RS', 45.1464, 17.99916),
    City(125, 'Derventa', 'Regija Doboj', 'RS', 44.97671, 17.90696),
    City(134, 'Doboj', 'Regija Doboj', 'RS', 44.7201, 18.0833),
    City(74, 'Donji Žabar', 'Regija Doboj', 'RS', 44.94812, 18.64222),
    City(116, 'Modriča', 'Regija Doboj', 'RS', 44.95652, 18.30114),
    City(57, 'Pelagićevo', 'Regija Doboj', 'RS', 44.90642, 18.61191),
    City(135, 'Petrovo', 'Regija Doboj', 'RS', 44.6326, 18.36098),
    City(47, 'Šamac', 'Regija Doboj', 'RS', 45.06069, 18.46935),
    City(138, 'Stanari', 'Regija Doboj', 'RS', 44.75173, 17.83795),
    City(52, 'Teslić', 'Regija Doboj', 'RS', 44.60696, 17.85925),
    City(137, 'Vukosavlje', 'Regija Doboj', 'RS', 44.97774, 18.28849),
    # Regija Banja Luka
    City(79, 'Banja Luka', 'Regija Banja Luka', 'RS', 44.76995, 17.18976),
    City(108, 'Čelinac', 'Regija Banja Luka', 'RS', 44.72417, 17.31936),
    City(72, 'Gradiška', 'Regija Banja Luka', 'RS', 45.14217, 17.25341),
    City(68, 'Jezero', 'Regija Banja Luka', 'RS', 44.35001, 17.17095),
    City(67, 'Kneževo', 'Regija Banja Luka', 'RS', 44.48993, 17.38009),
    City(119, 'Kotor Varoš', 'Regija Banja Luka', 'RS', 44.62048, 17.3698),
    City(118, 'Laktaši', 'Regija Banja Luka', 'RS', 44.9074, 17.30303),
    City(61, 'Mrkonjić Grad', 'Regija Banja Luka', 'RS', 44.4166, 17.08426),
    City(114, 'Prnjavor', 'Regija Banja Luka', 'RS', 44.86864, 17.66318),
    City(122, 'Ribnik', 'Regija Banja Luka', 'RS', 44.41778, 16.81833),
    City(45, 'Šipovo', 'Regija Banja Luka', 'RS', 44.28094, 17.0853),
    City(53, 'Srbac', 'Regija Banja Luka', 'RS', 45.09615, 17.51913),
    # Regija Istočno Sarajevo
    City(123, 'Han Pijesak', 'Regija Istočno Sarajevo', 'RS', 44.08129, 18.95306),
    City(71, 'Istočna Ilidža', 'Regija Istočno Sarajevo', 'RS', 43.81609, 18.35519),
    City(69, 'Istočni Stari Grad', 'Regija Istočno Sarajevo', 'RS', 43.87838, 18.49473),
    City(121, 'Istočno Sarajevo', 'Regija Istočno Sarajevo', 'RS', 43.81558, 18.35677),
    City(58, 'Pale', 'Regija Istočno Sarajevo', 'RS', 43.8141, 18.56927),
    City(55, 'Rogatica', 'Regija Istočno Sarajevo', 'RS', 43.79974, 19.00221),
    City(54, 'Rudo', 'Regija Istočno Sarajevo', 'RS', 43.61741, 19.36665),
    City(113, 'Sokolac', 'Regija Istočno Sarajevo', 'RS', 43.93721, 18.79937),
    City(110, 'Višegrad', 'Regija Istočno Sarajevo', 'RS', 43.78081, 19.29116),
    # Brčko distrikt
    City(75, 'Brčko', 'Brčko distrikt', 'BD', 44.87115, 18.80923),
)

_EARTH_RADIUS_KM = 6371.0088


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Straight-line (great-circle) distance in kilometres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_RADIUS_KM * math.asin(math.sqrt(min(1.0, h)))


def place_distance_km(a: Place, b: Place) -> float:
    return distance_km(a.lat, a.lon, b.lat, b.lon)


def _key(text: str) -> str:
    """``text`` folded for matching: no case, diacritics, hyphens or extra spaces."""
    folded = text.casefold().replace("đ", "dj")
    folded = "".join(
        ch for ch in unicodedata.normalize("NFKD", folded) if not unicodedata.combining(ch)
    )
    return " ".join(folded.replace("-", " ").split())


def _group(name: str, kind: str, cities: list[City]) -> Place:
    lat = sum(c.lat for c in cities) / len(cities)
    lon = sum(c.lon for c in cities) / len(cities)
    extent = max(distance_km(lat, lon, c.lat, c.lon) for c in cities)
    return Place(name, kind, lat, lon, frozenset(c.olx_id for c in cities), round(extent, 1))


@lru_cache(maxsize=1)
def _index() -> dict[str, Place]:
    """Every name a place answers to, most specific kind first."""
    index: dict[str, Place] = {}

    def add(name: str, place: Place) -> None:
        index.setdefault(_key(name), place)

    city_names = {_key(c.name) for c in CITIES}
    for c in CITIES:
        add(c.name, Place(c.name, "city", c.lat, c.lon, frozenset({c.olx_id}), 0.0))
    # "Gornji Vakuf-Uskoplje" also answers to "Uskoplje", unless that is another city.
    for c in CITIES:
        if "-" in c.name and " - " not in c.name:
            for part in c.name.split("-"):
                if _key(part) not in city_names:
                    add(part, index[_key(c.name)])

    towns: dict[str, list[City]] = {}
    for c in CITIES:
        if " - " in c.name:
            towns.setdefault(c.name.split(" - ")[0], []).append(c)
    for town, members in towns.items():
        add(town, _group(town, "town", members))

    regions: dict[str, list[City]] = {}
    for c in CITIES:
        regions.setdefault(c.region, []).append(c)
    for region, members in regions.items():
        add(region, _group(region, "region", members))

    for code, names in ENTITY_NAMES.items():
        members = [c for c in CITIES if c.entity == code]
        place = _group(names[0], "entity", members)
        for name in (code, *names):
            add(name, place)
    return index


@lru_cache(maxsize=1)
def _by_id() -> dict[int, City]:
    return {c.olx_id: c for c in CITIES}


def city_by_olx_id(city_id: object) -> City | None:
    """The city OLX numbers ``city_id``, or ``None`` when it is not a known id."""
    if isinstance(city_id, bool):
        return None
    try:
        return _by_id().get(int(city_id))  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None


@lru_cache(maxsize=1024)
def find_place(text: str | None) -> Place | None:
    """The place ``text`` names, or ``None`` when it names none of them."""
    if not text or not text.strip():
        return None
    return _index().get(_key(text))


def place_names() -> list[str]:
    """Proper names of every place, for suggestions in the settings form."""
    seen: dict[str, None] = {}
    for place in _index().values():
        seen.setdefault(place.name, None)
    return sorted(seen, key=_key)


#: The regions as OLX's location menu lists them, under their entity.
REGION_ORDER: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("FBiH", (
        "Unsko-sanski kanton", "Posavski kanton", "Tuzlanski kanton", "Zeničko-dobojski kanton",
        "Bosansko-podrinjski kanton", "Srednjobosanski kanton", "Hercegovačko-neretvanski kanton",
        "Zapadnohercegovački kanton", "Kanton Sarajevo", "Kanton 10",
    )),
    ("RS", (
        "Regija Banja Luka", "Regija Prijedor", "Regija Doboj", "Regija Bijeljina",
        "Regija Istočno Sarajevo", "Regija Trebinje",
    )),
    ("BD", ("Brčko distrikt",)),
)

#: Bosnian alphabetical order: Č and Ć after C, Đ after D, Š after S, Ž after Z.
_LETTER_ORDER = str.maketrans({"č": "c\uffff1", "ć": "c\uffff2", "đ": "d\uffff", "š": "s\uffff", "ž": "z\uffff"})


def bosnian_order(name: str) -> str:
    """A sort key that puts names in Bosnian alphabetical order."""
    return name.casefold().translate(_LETTER_ORDER)


@dataclass(frozen=True)
class Region:
    name: str
    cities: tuple[str, ...]


@dataclass(frozen=True)
class Entity:
    name: str
    regions: tuple[Region, ...]


@lru_cache(maxsize=1)
def location_tree() -> tuple[Entity, ...]:
    """Entities, their cantons or regions, and the places in each, in the
    order of OLX's location menu (places in alphabetical order)."""
    by_region: dict[str, list[str]] = {}
    for c in CITIES:
        by_region.setdefault(c.region, []).append(c.name)
    return tuple(
        Entity(
            ENTITY_NAMES[code][0],
            tuple(Region(r, tuple(sorted(by_region[r], key=bosnian_order))) for r in regions),
        )
        for code, regions in REGION_ORDER
    )


def selection_label(names: list[str] | tuple[str, ...]) -> str:
    """'All of Bosnia and Herzegovina', 'Tuzla, Lukavac' or 'Tuzla, Lukavac and 3 more'."""
    if not names:
        return _("All of Bosnia and Herzegovina")
    if len(names) <= 3:
        return ", ".join(names)
    return _("{first}, {second} and {n} more", first=names[0], second=names[1], n=len(names) - 2)


__all__ = [
    "CITIES",
    "City",
    "Entity",
    "Place",
    "REGION_ORDER",
    "Region",
    "bosnian_order",
    "city_by_olx_id",
    "distance_km",
    "find_place",
    "location_tree",
    "place_distance_km",
    "place_names",
    "selection_label",
]
